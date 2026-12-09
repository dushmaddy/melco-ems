@echo off
rem Build agc_reader.exe (same Python as the bridge build; needs pycomm3 and pyinstaller)
pip install pycomm3 pyinstaller
pyinstaller --onedir --name agc_reader agc_reader.py
echo.
echo Done: dist\agc_reader.exe
