# Weather Data Logger (standalone, no config file)

A separate, independent Windows service from the main trigger-gated PLC
logger. Logs `WeatherData.SOLAR`, `WeatherData.TEMP`, and
`WeatherData.BARO` (all `Program:MainProgram`) continuously, every
minute, with **no trigger** - it runs at all times from startup until
stopped, and **never gives up** if the PLC connection drops: it logs
the failure and keeps retrying every 5 seconds, indefinitely.

## No config file - edit the script directly

Unlike the main logger, this one has everything hardcoded as constants
at the top of `weather_logger.py`:

```python
PLC_IP_ADDRESS = "192.168.1.10"      # <-- EDIT: your main PLC's IP
TARGET_USERNAME = "Administrator"    # <-- EDIT: whose Desktop to write to
POLL_INTERVAL_SECONDS = 60
TAGS = [
    ("WeatherData.SOLAR", "Program:MainProgram"),
    ("WeatherData.TEMP", "Program:MainProgram"),
    ("WeatherData.BARO", "Program:MainProgram"),
]
```

**Edit these BEFORE building the exe** - changing anything afterward
means editing the script and rebuilding, since there's no external file
to read settings from at runtime.

## Output

- CSV: `C:\Users\<TARGET_USERNAME>\Desktop\Weather Data Log\<YYYYMMDD>.csv`
  (just the date as the filename, rotates at midnight)
- App log: `logs\weather_logger.log`
- Status: `weather_status.json` (same format as the main logger's, for
  diagnostics - no tray app currently reads this one)
- Manual stop: create `weather_stop.flag` next to the exe

## Deploying alongside the main PLC logger

Every file this script touches is prefixed "weather" (log, status,
stop-flag) and its CSVs go into a distinctly-named Desktop folder
("Weather Data Log" vs. the main logger's folder) - so it's safe to
copy `weather_logger.exe` into the same deployment folder as
`plc_logger.exe` without anything colliding. They run as two completely
independent Windows services.

## Build & install

1. Edit the constants at the top of `weather_logger.py` (see above).
2. Run `build_weather_exe.bat` (same prerequisites as the main logger's
   build script - Python + pip on a Windows machine).
3. Copy `weather_logger.exe` into your deployment folder.
4. Run `install_weather_service.bat` as Administrator (reuses the same
   `nssm.exe` as the main logger's service, if it's in the same folder)
   to register it as the `WeatherDataLogger` Windows service - separate
   from the main logger's `PLCTagLogger` service, so you can start/stop/
   monitor each independently via `services.msc`.

## Key differences from the main PLC logger

| | Main logger (`plc_logger.exe`) | Weather logger (`weather_logger.exe`) |
|---|---|---|
| Config | `config.ini` | None - hardcoded constants |
| Tags | `tags.txt` (editable, hot-reload) | Hardcoded, 3 fixed tags |
| Trigger | Yes - starts/stops on a tag threshold | None - always logging |
| On PLC disconnect | Logs error, emails alert, **exits** | Logs error, **retries forever**, never exits |
| Email alerts | Optional, configurable | None |
