@echo off
REM ======================================================================
REM  build_exe.bat - builds EssBridge.exe (PyInstaller, one-folder build)
REM
REM  Put this file next to bridge.py, config.yaml and requirements.txt,
REM  then double-click it or run it from a command prompt.
REM
REM  Result:  dist\EssBridge\EssBridge.exe  +  dist\EssBridge\_internal\
REM           (config.yaml is copied into dist\EssBridge\ as well)
REM  Deploy:  copy the whole dist\EssBridge\ folder to C:\ESSBridge\
REM ======================================================================

setlocal
cd /d "%~dp0"

echo.
echo === 1/5  Checking Python ===
python --version
if errorlevel 1 (
    echo ERROR: Python not found on PATH.
    goto :fail
)

echo.
echo === 2/5  Installing / updating build requirements ===
python -m pip install --upgrade pip pyinstaller
if errorlevel 1 goto :fail
python -m pip install -r requirements.txt
if errorlevel 1 goto :fail

echo.
echo === 3/5  Checking config before building ===
python bridge.py -c config.yaml --check
if errorlevel 1 (
    echo ERROR: config.yaml check failed - fix it before building.
    goto :fail
)

echo.
echo === 4/5  Building EssBridge.exe (one folder) ===
if exist build rmdir /s /q build
if exist dist\EssBridge rmdir /s /q dist\EssBridge
if exist EssBridge.spec del /q EssBridge.spec
python -m PyInstaller --onedir --console --clean --noconfirm --name EssBridge bridge.py
if errorlevel 1 goto :fail
copy /y config.yaml dist\EssBridge\ >nul

echo.
echo === 5/5  Testing the built exe ===
dist\EssBridge\EssBridge.exe -c config.yaml --check
if errorlevel 1 (
    echo ERROR: the built exe did not start correctly.
    goto :fail
)

echo.
echo ======================================================================
echo  BUILD OK:  %~dp0dist\EssBridge\
echo.
echo  To deploy to the service PC (admin PowerShell there):
echo    cd C:\ESSBridge
echo    .\nssm stop EssBridge
echo    copy EssBridge.exe and the _internal folder over the old ones
echo    (keep the existing config.yaml unless it needs changing)
echo    .\nssm start EssBridge
echo ======================================================================
echo.
pause
exit /b 0

:fail
echo.
echo ======================================================================
echo  BUILD FAILED - see the messages above.
echo ======================================================================
echo.
pause
exit /b 1
