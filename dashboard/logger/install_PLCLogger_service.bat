@echo off
REM ------------------------------------------------------------------
REM install_service.bat
REM Registers plc_logger.exe as a Windows service using NSSM, with
REM auto-start at boot and auto-restart on crash.
REM
REM PREREQUISITES (do these first):
REM   1. Run this script as Administrator (right-click > Run as administrator).
REM   2. Download NSSM from https://nssm.cc/download and place nssm.exe
REM      in this same folder (or edit NSSM_PATH below to point to it).
REM   3. Make sure plc_logger.exe, config.ini, and tags.txt are already
REM      in this folder, and config.ini is filled in correctly.
REM ------------------------------------------------------------------

set SERVICE_NAME=PLCTagLogger
set NSSM_PATH=%~dp0nssm.exe
set EXE_PATH=%~dp0plc_logger.exe
set APP_DIR=%~dp0

if not exist "%NSSM_PATH%" (
    echo ERROR: nssm.exe not found at %NSSM_PATH%
    echo Download it from https://nssm.cc/download and place nssm.exe
    echo in this same folder, then run this script again.
    pause
    exit /b 1
)

if not exist "%EXE_PATH%" (
    echo ERROR: plc_logger.exe not found at %EXE_PATH%
    echo Build it first with build_exe.bat.
    pause
    exit /b 1
)

echo Installing service "%SERVICE_NAME%" ...
"%NSSM_PATH%" install %SERVICE_NAME% "%EXE_PATH%"
if errorlevel 1 goto :failed

echo Setting startup directory ...
"%NSSM_PATH%" set %SERVICE_NAME% AppDirectory "%APP_DIR%"

echo Setting service to start automatically at boot ...
"%NSSM_PATH%" set %SERVICE_NAME% Start SERVICE_AUTO_START

echo Setting auto-restart on crash (restart after 5 seconds) ...
"%NSSM_PATH%" set %SERVICE_NAME% AppExit Default Restart
"%NSSM_PATH%" set %SERVICE_NAME% AppRestartDelay 5000

echo Redirecting the service's own console output to log files
echo (separate from logs\plc_logger.log, useful if the app fails to
echo even start up) ...
"%NSSM_PATH%" set %SERVICE_NAME% AppStdout "%APP_DIR%logs\service_stdout.log"
"%NSSM_PATH%" set %SERVICE_NAME% AppStderr "%APP_DIR%logs\service_stderr.log"

echo.
echo ------------------------------------------------------------------
echo Service "%SERVICE_NAME%" installed.
echo.
echo Start it now with:   net start %SERVICE_NAME%
echo Stop it with:        net stop %SERVICE_NAME%
echo Or use the Windows Services console (services.msc).
echo.
echo To uninstall later:  "%NSSM_PATH%" remove %SERVICE_NAME% confirm
echo ------------------------------------------------------------------
pause
exit /b 0

:failed
echo.
echo Service installation failed - see the errors above.
pause
exit /b 1
