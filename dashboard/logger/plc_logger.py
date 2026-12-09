#!/usr/bin/env python3
"""
plc_logger.py
=============
Continuously polls tags from an Allen Bradley ControlLogix / CompactLogix
processor (via pycomm3) and logs data in "wide" format to a CSV file that
automatically rotates once per day:

    Timestamp,Tag1,Tag2,Tag3,...
    2026-09-18 08:00:00,748.7,-22.1,54.6,...

Logging is GATED by a trigger tag (see [TRIGGER] in config.ini): nothing
is written to the CSV until the trigger tag's value rises above
start_above, and logging stops (no more rows written) once it falls
below stop_below. Between the two thresholds, whatever state is
currently active is simply held (hysteresis) so a value hovering near
one threshold doesn't rapidly start/stop logging. The trigger tag is
read every poll cycle regardless of state; the rest of tags.txt is only
read (and only written to the CSV) while logging is active.

Designed to run as a Windows service (via NSSM wrapping this exe). A
small status file (see [LOGGING] status_file) is rewritten once per
poll cycle with the current state and a timestamp, for a separate tray
application to read and display - this script has no UI of its own.

CSV files are written to a SPECIFIC named user's Desktop (see
[LOGGING] target_username / desktop_subfolder_name), not the account
the service runs as and not whoever is interactively logged in - see
config.ini for details. All other relative paths in config.ini (tag
file, app log folder, status file, stop flag file) are resolved
relative to config.ini's own folder, so the whole deployment folder can
be moved/copied anywhere and still work correctly.

Usage:
    plc_logger.exe [--config <path to config.ini>]

Stop with Ctrl+C (or NSSM's Stop) for a clean shutdown - no alert email
is sent for a normal stop. A stop-flag file (see config.ini) is also
supported as a manual/secondary way to request a clean shutdown.
"""

import argparse
import configparser
import csv
import json
import logging
import os
import smtplib
import sys
import time
from datetime import datetime
from email.mime.text import MIMEText

from pycomm3 import LogixDriver
from pycomm3.exceptions import CommError, PycommError


class StopRequested(Exception):
    """Raised when an external stop-flag file is detected, so it can be
    handled the same way as a Ctrl+C (clean shutdown, no alert email)."""
    pass


# --------------------------------------------------------------------------
# Path resolution helpers
# --------------------------------------------------------------------------

def _default_config_path() -> str:
    """
    Default location of config.ini: next to this script when run as a
    .py file, or next to the actual .exe (via sys.executable) when
    frozen by PyInstaller - never the OS's current working directory,
    which isn't reliably the exe's own folder depending on how it was
    launched (double-click, NSSM, Task Scheduler, etc.).
    """
    if getattr(sys, "frozen", False):
        base_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, "config.ini")


def _resolve_relative(path_value: str, config_dir: str) -> str:
    """Resolve a possibly-relative path from config.ini against the
    folder config.ini itself lives in, so the whole deployment folder
    can be moved/copied anywhere and every relative path still works."""
    if os.path.isabs(path_value):
        return path_value
    return os.path.join(config_dir, path_value)


def resolve_desktop_csv_folder(target_username: str, subfolder_name: str) -> str:
    """
    Resolve the CSV output folder to a SPECIFIC named user's Desktop,
    regardless of which account this service runs as or who (if anyone)
    is interactively logged in. That user must have logged into this
    machine at least once already, so Windows has created their
    C:\\Users\\<target_username>\\ profile folder - this function can
    create the subfolder inside it, but not the profile folder itself.
    """
    if sys.platform.startswith("win"):
        return os.path.join("C:\\Users", target_username, "Desktop", subfolder_name)
    # Non-Windows fallback - only relevant for testing this script's
    # logic outside its intended Windows-service environment.
    return os.path.join(os.path.expanduser("~"), "Desktop", subfolder_name)


# --------------------------------------------------------------------------
# Configuration loading
# --------------------------------------------------------------------------

def load_config(config_path: str) -> configparser.ConfigParser:
    if not os.path.isfile(config_path):
        sys.exit(f"Config file not found: {config_path}")
    cfg = configparser.ConfigParser()
    cfg.read(config_path)
    return cfg


# --------------------------------------------------------------------------
# Tag scope handling
# --------------------------------------------------------------------------

def build_full_tag_path(tag_name: str, scope: str) -> str:
    """
    Turn a display tag name + scope label into the full path pycomm3
    needs to read it:
      - "Controller" (or blank)  -> just the tag name
      - "Program:ProgramName"    -> "Program:ProgramName.TagName"
    """
    scope = (scope or "Controller").strip()
    if scope.lower() == "controller":
        return tag_name
    if scope.lower().startswith("program:"):
        program_name = scope.split(":", 1)[1].strip()
        return f"Program:{program_name}.{tag_name}"
    # Unrecognized scope syntax - fall back to treating it as controller
    # scoped rather than failing outright.
    return tag_name


def parse_tag_line(line: str):
    """
    Parse one line of the tags file into (display_name, scope, full_tag_path).
    """
    # Strip comments: everything from the first '#' onward, whether the
    # line starts with '#' (a whole-line comment) or the '#' appears
    # later (an inline/trailing comment after a real tag entry).
    if "#" in line:
        line = line.split("#", 1)[0]
    line = line.strip()
    if not line:
        return None

    parts = [p.strip() for p in line.split(",")]
    tag_name = parts[0]
    scope = parts[1] if len(parts) > 1 and parts[1] else "Controller"

    full_tag = build_full_tag_path(tag_name, scope)
    scope_label = scope if scope.lower() != "controller" else "Controller"
    return tag_name, scope_label, full_tag


def load_tags(tag_file_path: str, logger: logging.Logger):
    tags = []
    try:
        with open(tag_file_path, "r") as f:
            for raw_line in f:
                parsed = parse_tag_line(raw_line)
                if parsed:
                    tags.append(parsed)
    except FileNotFoundError:
        logger.error(f"Tag file not found: {tag_file_path}")
    return tags


# --------------------------------------------------------------------------
# Value flattening (arrays / UDTs -> one column per leaf value)
# --------------------------------------------------------------------------

def flatten_value(base_name: str, value, decimal_places: int = None):
    """
    Recursively expand a value into a flat list of (column_name, leaf_value)
    pairs.

    - Scalars (int, float, bool, str) are returned as-is: [(base_name, value)]
    - Lists/tuples (arrays) become base_name[0], base_name[1], ...
    - Dicts (UDTs / structures) become base_name.Member1, base_name.Member2, ...
    - Nested combinations (array of UDTs, UDT containing an array, etc.)
      are expanded recursively, e.g. MyUDT.SubArray[2].Temperature

    If decimal_places is given, float values are rounded to that many
    decimal places (PLC REAL tags are 32-bit floats; converting them to
    Python's 64-bit floats can otherwise show long strings of
    meaningless digits).
    """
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
        # bool is a subclass of int, not float, so this never touches BOOL tags
        value = round(value, decimal_places)

    return [(base_name, value)]


# --------------------------------------------------------------------------
# CSV handling - wide format, daily rotation, auto-widening columns
# --------------------------------------------------------------------------

class WideCsvWriter:
    """
    Writes one row per poll cycle: Timestamp + one column per tag/leaf value.
    Rotates to a new file each day. If a poll cycle introduces a column that
    isn't in the current file yet, the file is rewritten with the new
    column added to the header and blank-backfilled for all earlier rows.
    Columns already established are never removed, even if a tag is later
    dropped from tags.txt - its column just goes blank going forward.
    """

    def __init__(self, output_folder: str, logger: logging.Logger):
        self.output_folder = output_folder
        self.logger = logger
        os.makedirs(self.output_folder, exist_ok=True)

        self._current_date = None
        self._file_path = None
        self._columns = []  # ordered list of column names, excluding "Timestamp"
        self._file = None   # open file handle in append mode, or None
        self._ensure_current_file()

    def _file_path_for_today(self) -> str:
        date_str = datetime.now().strftime("%Y-%m-%d")
        return os.path.join(self.output_folder, f"plc_log_{date_str}.csv")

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
                self._columns = header[1:]  # drop "Timestamp"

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
            f"New tag column(s) detected: {', '.join(new_columns)}. "
            f"Widening {os.path.basename(self._file_path)} "
            f"({len(old_rows)} existing row(s) backfilled with blanks)."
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
# Status file (read by the separate tray app - this script has no UI)
# --------------------------------------------------------------------------

def write_status(status_file_path: str, state: str, logger: logging.Logger,
                  trigger_value=None, error: str = None):
    """
    Atomically write the current state to a small JSON file for the tray
    app to read. Written once per poll cycle (and at key lifecycle
    points: startup, shutdown, error) - never blocks or raises on
    failure, since a status-file write problem should never take down
    the actual logging.
    """
    data = {
        "state": state,
        "last_updated": datetime.now().isoformat(sep=" ", timespec="seconds"),
    }
    if trigger_value is not None:
        data["trigger_value"] = trigger_value
    if error:
        data["error"] = error

    try:
        tmp_path = status_file_path + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(data, f)
        os.replace(tmp_path, status_file_path)  # atomic on Windows and POSIX
    except OSError as e:
        logger.warning(f"Could not write status file: {e}")


# --------------------------------------------------------------------------
# Email alerting
# --------------------------------------------------------------------------

def send_alert_email(cfg: configparser.ConfigParser, subject: str, body: str,
                      logger: logging.Logger):
    if not cfg.getboolean("ALERT_EMAIL", "enabled", fallback=False):
        return

    try:
        smtp_server = cfg.get("ALERT_EMAIL", "smtp_server")
        smtp_port = cfg.getint("ALERT_EMAIL", "smtp_port")
        use_tls = cfg.getboolean("ALERT_EMAIL", "use_tls", fallback=True)
        username = cfg.get("ALERT_EMAIL", "smtp_username")
        password = cfg.get("ALERT_EMAIL", "smtp_password")
        from_addr = cfg.get("ALERT_EMAIL", "from_address")
        to_addrs = [a.strip() for a in cfg.get("ALERT_EMAIL", "to_addresses").split(",")]

        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = ", ".join(to_addrs)

        with smtplib.SMTP(smtp_server, smtp_port, timeout=15) as server:
            if use_tls:
                server.starttls()
            server.login(username, password)
            server.sendmail(from_addr, to_addrs, msg.as_string())

        logger.info("Alert email sent.")
    except Exception as e:
        logger.error(f"Failed to send alert email: {e}")


# --------------------------------------------------------------------------
# Logging setup
# --------------------------------------------------------------------------

def setup_logger(app_log_folder: str) -> logging.Logger:
    os.makedirs(app_log_folder, exist_ok=True)
    log_path = os.path.join(app_log_folder, "plc_logger.log")

    logger = logging.getLogger("plc_logger")
    logger.setLevel(logging.INFO)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_path)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)
    logger.addHandler(console_handler)

    return logger


def _safe_mtime(path: str):
    try:
        return os.path.getmtime(path)
    except FileNotFoundError:
        return None


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Allen Bradley PLC tag logger")
    parser.add_argument("--config", default=None,
                         help="Path to config.ini (default: next to this script/exe)")
    args = parser.parse_args()
    config_path = args.config or _default_config_path()

    cfg = load_config(config_path)
    config_dir = os.path.dirname(os.path.abspath(config_path))

    # --- [PLC] ---
    ip_address = cfg.get("PLC", "ip_address")
    processor_slot = cfg.getint("PLC", "processor_slot", fallback=0)

    # --- [TAGS] ---
    tag_file_path = _resolve_relative(cfg.get("TAGS", "tag_file", fallback="tags.txt"), config_dir)

    # --- [TRIGGER] ---
    trigger_tag_name = cfg.get("TRIGGER", "tag_name")
    trigger_scope = cfg.get("TRIGGER", "scope", fallback="Controller")
    trigger_full_tag = build_full_tag_path(trigger_tag_name, trigger_scope)
    start_above = cfg.getfloat("TRIGGER", "start_above")
    stop_below = cfg.getfloat("TRIGGER", "stop_below")

    # --- [LOGGING] ---
    poll_interval = cfg.getfloat("LOGGING", "poll_interval_seconds", fallback=1.0)
    decimal_places = cfg.getint("LOGGING", "decimal_places", fallback=3)
    target_username = cfg.get("LOGGING", "target_username", fallback="Administrator")
    desktop_subfolder_name = cfg.get("LOGGING", "desktop_subfolder_name", fallback="PLC_CSV_Logs")
    csv_folder = resolve_desktop_csv_folder(target_username, desktop_subfolder_name)
    app_log_folder = _resolve_relative(cfg.get("LOGGING", "app_log_folder", fallback="logs"), config_dir)
    status_file_path = _resolve_relative(cfg.get("LOGGING", "status_file", fallback="status.json"), config_dir)
    stop_flag_path = _resolve_relative(cfg.get("LOGGING", "stop_flag_file", fallback="stop.flag"), config_dir)

    logger = setup_logger(app_log_folder)
    write_status(status_file_path, "Starting", logger)

    csv_writer = WideCsvWriter(csv_folder, logger)

    tags = load_tags(tag_file_path, logger)
    last_tag_file_mtime = _safe_mtime(tag_file_path)

    if not tags:
        logger.warning(
            f"No tags loaded from {tag_file_path}. "
            f"Add tags to the file; it will be picked up automatically."
        )

    logger.info(f"Connecting to PLC at {ip_address} (slot {processor_slot})...")
    logger.info(f"CSV output folder: {csv_folder}")
    logger.info(
        f"Trigger tag: {trigger_full_tag} "
        f"(start_above={start_above}, stop_below={stop_below})"
    )

    logging_active = False

    try:
        with LogixDriver(f"{ip_address}/{processor_slot}") as plc:
            if not plc.connected:
                raise CommError("Could not establish connection to PLC.")

            logger.info(f"Connected to PLC: {plc.info.get('product_name', 'Unknown')}")
            logger.info(f"Waiting for trigger tag to exceed {start_above}. "
                        f"Polling every {poll_interval}s. Press Ctrl+C to stop.")
            write_status(status_file_path, "Waiting", logger)

            while True:
                loop_start = time.time()

                # Check for an external stop request (manual/secondary to NSSM)
                if os.path.isfile(stop_flag_path):
                    logger.info("Stop flag detected - shutting down gracefully.")
                    try:
                        os.remove(stop_flag_path)
                    except OSError:
                        pass
                    raise StopRequested()

                # Hot-reload tag list if the file has changed on disk
                current_mtime = _safe_mtime(tag_file_path)
                if current_mtime != last_tag_file_mtime:
                    logger.info("Tag file change detected - reloading tag list.")
                    tags = load_tags(tag_file_path, logger)
                    last_tag_file_mtime = current_mtime
                    logger.info(f"Now logging {len(tags)} tag(s).")

                # --- Trigger evaluation (every cycle, regardless of state) ---
                trigger_value_for_status = None
                trigger_result = plc.read(trigger_full_tag)
                if trigger_result.error:
                    logger.warning(
                        f"Trigger tag read error: {trigger_result.error}. "
                        f"Holding current state ({'Logging' if logging_active else 'Waiting'})."
                    )
                else:
                    # BOOL triggers arrive as True/False: treat them as 1/0 so the same
                    # thresholds work (use start_above = 0.5 and stop_below = 0.5 for a BOOL).
                    try:
                        trigger_value_for_status = float(trigger_result.value)
                    except (TypeError, ValueError):
                        logger.warning(f"Trigger tag value {trigger_result.value!r} is not numeric. "
                                       f"Holding current state.")
                        trigger_value_for_status = None
                if trigger_value_for_status is not None:
                    if not logging_active and trigger_value_for_status > start_above:
                        logging_active = True
                        logger.info(
                            f"Trigger value {trigger_value_for_status} > {start_above} "
                            f"- logging STARTED."
                        )
                    elif logging_active and trigger_value_for_status < stop_below:
                        logging_active = False
                        logger.info(
                            f"Trigger value {trigger_value_for_status} < {stop_below} "
                            f"- logging STOPPED."
                        )
                    # else: within the hysteresis band - hold current state

                # --- Read & log tags, only while active ---
                if logging_active and tags:
                    timestamp = datetime.now().isoformat(sep=" ", timespec="seconds")
                    full_tag_paths = [t[2] for t in tags]

                    results = plc.read(*full_tag_paths)
                    if not isinstance(results, list):
                        results = [results]

                    value_map = {}
                    for (tag_name, scope_label, _full_tag), result in zip(tags, results):
                        if result.error:
                            value_map[tag_name] = "ERROR"
                            logger.warning(
                                f"Read error for tag '{tag_name}' ({scope_label}): {result.error}"
                            )
                        else:
                            for column_name, leaf_value in flatten_value(
                                    tag_name, result.value, decimal_places):
                                value_map[column_name] = leaf_value

                    csv_writer.write_row(timestamp, value_map)

                write_status(
                    status_file_path,
                    "Logging" if logging_active else "Waiting",
                    logger,
                    trigger_value=trigger_value_for_status,
                )

                elapsed = time.time() - loop_start
                sleep_time = max(0.0, poll_interval - elapsed)
                time.sleep(sleep_time)

    except (KeyboardInterrupt, StopRequested):
        write_status(status_file_path, "Stopped", logger)
        logger.info("Logging stopped (manual/service stop). No alert email sent.")

    except (CommError, PycommError, OSError) as e:
        error_message = f"Lost connection to PLC at {ip_address}: {e}"
        logger.critical(error_message)
        write_status(status_file_path, "Error", logger, error=str(e))
        send_alert_email(
            cfg,
            subject=f"PLC Logger ALERT - Connection Lost ({ip_address})",
            body=(
                f"The PLC logger lost connection to the controller and has stopped.\n\n"
                f"PLC IP: {ip_address}\n"
                f"Time: {datetime.now().isoformat(sep=' ', timespec='seconds')}\n"
                f"Error: {e}\n"
            ),
            logger=logger,
        )
        sys.exit(1)

    finally:
        csv_writer.close()


if __name__ == "__main__":
    main()
