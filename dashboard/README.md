# Dashboard, loggers and live plotter

| Folder / file | Service | What it does |
|---|---|---|
| `plc_live_plotter.py` | `PLCLivePlotter` | Web dashboard on port 8080: live trends, system overview, ESS & PCS control, alarms and events, load-bank automation, DG coolant/refuel monitor, alternative-data notice. Serves `ess_live_viewer.html` and `ess_log_viewer.html`, which must sit next to the exe. |
| `logger/plc_logger.py` | `PLCTagLogger` | Trigger-gated CSV logger, one wide CSV per day. |
| `weather/weather_logger.py` | `WeatherDataLogger` | Logs `WeatherData` SOLAR/TEMP/BARO every minute. |
| `config.ini`, `tags.txt` | shared | PLC address, trigger, logging, `[LIVE]` and `[DASH]` settings; tag list (hot-reloaded). |

Deployment root on the server: `C:\PLCLogger\`, with `plc_live_plotter\` as a subfolder.

`config.ini` holds only placeholder SMTP settings. Keep a real SMTP password out of Git.

Not used and not in the repo: the logger tray app and the standalone single-tag reader. `plc_logger.py` still writes `status.json` for the tray app, and nothing reads it now.
