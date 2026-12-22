@echo off
setlocal
set "BASH="
if not defined BASH (
    for /f "delims=" %%i in ('where bash 2^>nul') do (
        echo ITER [%%i]
        if not defined BASH call :try_bash "%%i"
    )
)
echo FINAL=[%BASH%]
exit /b 0
:try_bash
if defined BASH goto :eof
if not exist "%~1" (echo noexist [%~1] & goto :eof)
echo "%~1" | findstr /i /c:"git" >nul || (echo nogit & goto :eof)
"%~1" --version 2>nul | findstr /i /c:"msys" /c:"mingw" /c:"cygwin" >nul || (echo nover & goto :eof)
set "BASH=%~1"
echo SET [%BASH%]
goto :eof
