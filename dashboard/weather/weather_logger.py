#!/usr/bin/env python3
"""
weather_logger.py
==================
Standalone, fully self-contained Windows service: continuously polls
three hardcoded WeatherData tags from the main ControlLogix/CompactLogix
processor and logs them to a daily CSV file on a specific user's
Desktop. No config file, no tags file - every setting is a constant at
the top of this script (edit and rebuild the exe to change anything).

No trigger - logs every poll cycle, at all times, from startup until
stopped. No email alerting - if the PLC connection is lost, this script
NEVER gives up: it logs the failure, waits, and keeps retrying the
connection forever. The only way it stops is a clean shutdown request
(Ctrl+C, or the stop-flag file for NSSM/service management).

This is a separate, independent service from plc_logger.py - its own
exe, its own log/status/stop-flag filenames (all prefixed "weather"),
designed to coexist in the same deployment folder without collisions.

CSV format - wide, one row per poll cycle, filename is just the current
date (no prefix), rotating at midnight:

    Timestamp,WeatherData.SOLAR,WeatherData.TEMP,WeatherData.BARO
    2026-09-30 08:00:00,412.5,22.3,1013.2
    2026-09-30 08:01:00,413.1,22.3,1013.1

Usage:
    weather_logger.exe

Stop with Ctrl+C, or by creating weather_stop.flag next to this exe,
for a clean shutdown.
"""

import csv
import json
import logging
import os
import sys
import time
from datetime import datetime

from pycomm3 import LogixDriver
from pycomm3.exceptions import CommError, PycommError


# ==========================================================================
# HARDCODED SETTINGS - edit these and rebuild the exe to change anything
# ==========================================================================

PLC_IP_ADDRESS = "172.16.27.151"      # <-- EDIT: your main PLC's IP address
PLC_PROCESSOR_SLOT = 2

POLL_INTERVAL_SECONDS = 60           # 1 minute, as requested
DECIMAL_PLACES = 1                   # float rounding (see flatten_value)

# Tags to log: (tag_name, scope). Scope is "Controller" or "Program:Name".
TAGS = [
    ("WeatherData.SOLAR", "Program:MainProgram"),
    ("WeatherData.TEMP", "Program:MainProgram"),
    ("WeatherData.BARO", "Program:MainProgram"),
]

# Portable Desktop CSV location - same mechanism as the main logger.
TARGET_USERNAME = "Administrator"    # <-- EDIT: whose Desktop to write to
DESKTOP_SUBFOLDER_NAME = "Weather Data Log"

APP_LOG_FOLDER = "logs"              # resolved relative to this exe's folder
STATUS_FILE_NAME = "weather_status.json"
STOP_FLAG_FILE_NAME = "weather_stop.flag"

# How long to wait between reconnect attempts after losing the PLC
# connection. This script NEVER gives up - it just keeps retrying.
RECONNECT_DELAY_SECONDS = 60


class StopRequested(Exception):
    """Raised when the stop-flag file is detected, for a clean shutdown."""
    pass


# --------------------------------------------------------------------------
# Path resolution
# --------------------------------------------------------------------------

def _get_base_dir() -> str:
    """Folder this script/exe actually lives in - next to the real .exe
    (via sys.executable) when frozen by PyInstaller, never a PyInstaller
    temp extraction folder or the OS's working directory."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def resolve_desktop_csv_folder(target_username: str, subfolder_name: str) -> str:
    """Resolve the CSV folder to a SPECIFIC named user's Desktop, regardless
    of which account this service runs as. That user must have logged into
    this machine at least once already, so Windows has created their
    C:\\Users\\<target_username>\\ profile folder."""
    if sys.platform.startswith("win"):
        return os.path.join("C:\\Users", target_username, "Desktop", subfolder_name)
    return os.path.join(os.path.expanduser("~"), "Desktop", subfolder_name)


# --------------------------------------------------------------------------
# Tag scope handling
# --------------------------------------------------------------------------

def build_full_tag_path(tag_name: str, scope: str) -> str:
    scope = (scope or "Controller").strip()
    if scope.lower() == "controller":
        return tag_name
    if scope.lower().startswith("program:"):
        program_name = scope.split(":", 1)[1].strip()
        return f"Program:{program_name}.{tag_name}"
    return tag_name


# --------------------------------------------------------------------------
# Value flattening (arrays / UDTs -> one column per leaf value)
# --------------------------------------------------------------------------

def flatten_value(base_name: str, value, decimal_places: int = None):
    if isinstance(value, dict):
        pairs = []
        for member_name, member_value in value.items():
            pairs.extend(flatten_value(f"{base_name}.{member_name}", member_value, decimal_places))
        return pairs

    if isinstance(value, (list, tuple)):
        pairs = []
        for index, element in enumerate(value):
            pairs.extend(flatten_value(f"{base_name}[{index}]", element, decimal_places))
        return pairs

    if isinstance(value, float) and decimal_places is not None:
        value = round(value, decimal_places)

    return [(base_name, value)]


# --------------------------------------------------------------------------
# CSV handling - wide format, daily rotation (filename = date only),
# auto-widening columns
# --------------------------------------------------------------------------

class WideCsvWriter:
    def __init__(self, output_folder: str, logger: logging.Logger):
        self.output_folder = output_folder
        self.logger = logger
        os.makedirs(self.output_folder, exist_ok=True)

        self._current_date = None
        self._file_path = None
        self._columns = []
        self._file = None
        self._ensure_current_file()

    def _file_path_for_today(self) -> str:
        date_str = datetime.now().strftime("%Y%m%d")
        return os.path.join(self.output_folder, f"{date_str}.csv")

    def _ensure_current_file(self):
        today = datetime.now().date()
        if today == self._current_date:
            return

        if self._file:
            self._file.close()
            self._file = None

        self._file_path = self._file_path_for_today()
        self._columns = []

        if os.path.isfile(self._file_path):
            with open(self._file_path, "r", newline="") as f:
                reader = csv.reader(f)
                header = next(reader, None)
            if header:
                self._columns = header[1:]

        self._current_date = today
        self._open_append_handle()

    def _open_append_handle(self):
        file_is_new = not os.path.isfile(self._file_path)
        self._file = open(self._file_path, "a", newline="")
        if file_is_new:
            csv.writer(self._file).writerow(["Timestamp"] + self._columns)
            self._file.flush()

    def _widen_with_new_columns(self, new_columns):
        if self._file:
            self._file.close()
            self._file = None

        old_rows = []
        if os.path.isfile(self._file_path):
            with open(self._file_path, "r", newline="") as f:
                reader = csv.reader(f)
                next(reader, None)
                old_rows = list(reader)

        self.logger.info(
            f"New column(s): {', '.join(new_columns)}. "
            f"Widening {os.path.basename(self._file_path)} "
            f"({len(old_rows)} row(s) backfilled)."
        )

        self._columns.extend(new_columns)

        with open(self._file_path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Timestamp"] + self._columns)
            for row in old_rows:
                timestamp = row[0] if row else ""
                old_values = row[1:] if len(row) > 1 else []
                padded_values = old_values + [""] * (len(self._columns) - len(old_values))
                writer.writerow([timestamp] + padded_values)

        self._open_append_handle()

    def write_row(self, timestamp: str, value_map: dict):
        self._ensure_current_file()
        new_columns = [c for c in value_map.keys() if c not in self._columns]
        if new_columns:
            self._widen_with_new_columns(new_columns)
        row = [timestamp] + [value_map.get(col, "") for col in self._columns]
        csv.writer(self._file).writerow(row)
        self._file.flush()

    def close(self):
        if self._file:
            self._file.close()
            self._file = None


# --------------------------------------------------------------------------
# Status file
# --------------------------------------------------------------------------

def write_status(status_file_path: str, state: str, logger: logging.Logger, error: str = None):
    data = {
        "state": state,
        "last_updated": datetime.now().isoformat(sep=" ", timespec="seconds"),
    }
    if error:
        data["error"] = error
    try:
        tmp_path = status_file_path + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(data, f)
        os.replace(tmp_path, status_file_path)
    except OSError as e:
        logger.warning(f"Could not write status file: {e}")


# --------------------------------------------------------------------------
# Logging setup
# --------------------------------------------------------------------------

def setup_logger(app_log_folder: str) -> logging.Logger:
    os.makedirs(app_log_folder, exist_ok=True)
    log_path = os.path.join(app_log_folder, "weather_logger.log")

    logger = logging.getLogger("weather_logger")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_path)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)
    logger.addHandler(console_handler)

    return logger


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    base_dir = _get_base_dir()
    app_log_folder = os.path.join(base_dir, APP_LOG_FOLDER)
    status_file_path = os.path.join(base_dir, STATUS_FILE_NAME)
    stop_flag_path = os.path.join(base_dir, STOP_FLAG_FILE_NAME)
    csv_folder = resolve_desktop_csv_folder(TARGET_USERNAME, DESKTOP_SUBFOLDER_NAME)

    logger = setup_logger(app_log_folder)
    write_status(status_file_path, "Starting", logger)
    csv_writer = WideCsvWriter(csv_folder, logger)

    full_tags = [(name, scope, build_full_tag_path(name, scope)) for name, scope in TAGS]
    full_tag_paths = [t[2] for t in full_tags]

    logger.info(f"CSV output folder: {csv_folder}")
    logger.info(f"Logging {len(full_tags)} tag(s) every {POLL_INTERVAL_SECONDS}s. "
                f"No trigger - always on. Never gives up on connection loss.")

    try:
        while True:  # outer loop: keep retrying the PLC connection forever
            if os.path.isfile(stop_flag_path):
                logger.info("Stop flag detected before (re)connect - shutting down.")
                try:
                    os.remove(stop_flag_path)
                except OSError:
                    pass
                raise StopRequested()

            try:
                logger.info(f"Connecting to PLC at {PLC_IP_ADDRESS} (slot {PLC_PROCESSOR_SLOT})...")
                with LogixDriver(f"{PLC_IP_ADDRESS}/{PLC_PROCESSOR_SLOT}") as plc:
                    if not plc.connected:
                        raise CommError("Could not establish connection to PLC.")

                    logger.info(f"Connected to PLC: {plc.info.get('product_name', 'Unknown')}")
                    write_status(status_file_path, "Running", logger)

                    while True:  # inner loop: poll while connected
                        loop_start = time.time()

                        if os.path.isfile(stop_flag_path):
                            logger.info("Stop flag detected - shutting down gracefully.")
                            try:
                                os.remove(stop_flag_path)
                            except OSError:
                                pass
                            raise StopRequested()

                        timestamp = datetime.now().isoformat(sep=" ", timespec="seconds")
                        results = plc.read(*full_tag_paths)
                        if not isinstance(results, list):
                            results = [results]

                        value_map = {}
                        for (tag_name, scope_label, _full_tag), result in zip(full_tags, results):
                            if result.error:
                                value_map[tag_name] = "ERROR"
                                logger.warning(
                                    f"Read error for tag '{tag_name}' ({scope_label}): {result.error}"
                                )
                            else:
                                for column_name, leaf_value in flatten_value(
                                        tag_name, result.value, DECIMAL_PLACES):
                                    value_map[column_name] = leaf_value

                        csv_writer.write_row(timestamp, value_map)
                        write_status(status_file_path, "Running", logger)

                        elapsed = time.time() - loop_start
                        time.sleep(max(0.0, POLL_INTERVAL_SECONDS - elapsed))

            except (CommError, PycommError, OSError) as e:
                logger.error(
                    f"Connection lost/failed: {e}. "
                    f"Retrying in {RECONNECT_DELAY_SECONDS}s - will keep trying indefinitely."
                )
                write_status(status_file_path, "Reconnecting", logger, error=str(e))
                time.sleep(RECONNECT_DELAY_SECONDS)
                continue  # back to the top of the outer loop to retry

    except (KeyboardInterrupt, StopRequested):
        write_status(status_file_path, "Stopped", logger)
        logger.info("Logging stopped (manual/service stop).")

    finally:
        csv_writer.close()


if __name__ == "__main__":
    main()
