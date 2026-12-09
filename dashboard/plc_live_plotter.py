"""
PLC Live Plotter
================
Polls the PLC directly (its own connection, independent of the logger and its
trigger) for the tags in the logger's tags.txt, and serves a live page you
open in any browser:

    http://<this PC's IP>:8080/

The page is the same viewer as ess_log_viewer.html (charts, PCS bit lamps,
sync-error dial, BMS badges) in live mode: the last hour of samples is kept
in memory, you can scrub back through it, and a red banner shows live alerts.

It reads the logger's config.ini (same folder) for the PLC address, the tag
file and decimal places. An optional [LIVE] section in that file changes the
settings below; nothing needs to be added for the defaults.

    [LIVE]
    port = 8080
    bind = 0.0.0.0                 ; use 127.0.0.1 to allow this PC only
    poll_interval_seconds = 1
    history_seconds = 3600
    apply_sign_rules = true        ; + = consume from grid, - = inject
    alert_debounce_samples = 1     ; consecutive samples needed to raise an alert
    dg1_reverse_below = 0          ; DG1 (CBA_5) active power below this = alert
    freq_low = 49.5
    freq_high = 50.5
    freq_ignore_below = 40         ; ignore feeders reading below this (de-energised)

Dashboard tabs (System overview, ESS & PCS, Alarms & events) take their tags
from an optional [DASH] section in config.ini (see config_dash_sample.ini).
Anything left blank there shows as *** and its control stays disabled.

Writes to the PLC (PCS Start / Stop / Fault Clear, the active power setpoint
and the ESS contactors) are always enabled and every interaction, including
rejected ones, is recorded in logs\\live_audit.log. The setpoint is limited
to [setpoint_min, setpoint_max] and contactor commands are refused while the
PCS output is not 0 kW.
"""

import argparse
import collections
import configparser
import datetime
import gzip
import json
import logging
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from urllib.parse import parse_qs, urlparse

try:
    from pycomm3 import LogixDriver
except Exception:  # lets the module be imported for tests without pycomm3
    LogixDriver = None

HTML_NAME = "ess_live_viewer.html"
HISTORY_NAME = "ess_log_viewer.html"


# --------------------------------------------------------------------------
# Paths / config / tags  (same conventions as plc_logger.py)
# --------------------------------------------------------------------------

def base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def build_full_tag_path(tag_name, scope):
    scope = (scope or "Controller").strip()
    if scope.lower() == "controller":
        return tag_name
    if scope.lower().startswith("program:"):
        return "Program:%s.%s" % (scope.split(":", 1)[1].strip(), tag_name)
    return tag_name


def parse_tag_line(line):
    if "#" in line:
        line = line.split("#", 1)[0]
    line = line.strip()
    if not line:
        return None
    parts = [p.strip() for p in line.split(",")]
    name = parts[0]
    scope = parts[1] if len(parts) > 1 and parts[1] else "Controller"
    return name, scope, build_full_tag_path(name, scope)


def load_tags(path, log):
    tags = []
    try:
        with open(path, "r") as f:
            for raw in f:
                t = parse_tag_line(raw)
                if t:
                    tags.append(t)
    except FileNotFoundError:
        log.error("Tag file not found: %s", path)
    return tags


def flatten_value(base, value, dp=None):
    if isinstance(value, dict):
        out = []
        for k, v in value.items():
            out.extend(flatten_value("%s.%s" % (base, k), v, dp))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for i, v in enumerate(value):
            out.extend(flatten_value("%s[%d]" % (base, i), v, dp))
        return out
    if isinstance(value, float) and dp is not None:
        value = round(value, dp)
    return [(base, value)]


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def to_number(v):
    """JSON-safe number or None."""
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        if v != v or v in (float("inf"), float("-inf")):
            return None
        return v
    return None


# --------------------------------------------------------------------------
# Sign convention (same rules as the log viewer)
# --------------------------------------------------------------------------

EM = "jp_energymeter2[3]"
C_LB1 = "cba_1_p_data.total_active_power"
C_PV1 = "cba_2_p_data.total_active_power"
C_ESS = "cba_4_p_data.total_active_power"
C_DG1 = "cba_5_p_data.total_active_power"
C_LB2 = "cbb_1_p_data.total_active_power"
C_PV2 = "cbb_2_p_data.total_active_power"


def apply_sign_rules(vals, lower):
    """Gives the convention used on every tab: DG and PV positive when generating, ESS positive on
    discharge and negative on charge, loads negative when consuming. Checked against the 22 Oct log:
    DG1 and PV raw values are already positive when generating, so they are left as read.
    The ESS feeder and LB2 get the auxiliary load (EM2[3]) added; ESS and load signs follow the rules below.
    vals: {column: number|None}; lower: {lowercase column: column}."""
    em = vals.get(lower.get(EM)) if EM in lower else None
    e = em if em is not None else 0
    ess, lb2, lb1 = lower.get(C_ESS), lower.get(C_LB2), lower.get(C_LB1)
    if ess and vals.get(ess) is not None:
        vals[ess] = vals[ess] + e
    if lb2 and vals.get(lb2) is not None:
        vals[lb2] = -(vals[lb2] + e)
    if lb1 and vals.get(lb1) is not None:
        vals[lb1] = -vals[lb1]
    rd = lower.get("jp_ess_pcs_realdatain[11]")
    if rd and vals.get(rd) is not None:
        vals[rd] = -vals[rd]


# --------------------------------------------------------------------------
# Dashboard (tabs 2-4): tag mapping, derived values, commands
# --------------------------------------------------------------------------

DASH_DEFAULTS = {
    # control mode
    "control_flag": "EMS_Enabled_HMI", "control_flag_ems_value": "1",
    # PCS
    "pcs_status": "JP_ESS_PCS_Status[8]", "pcs_output_power": "JP_ESS_PCS_RealDataIn[11]",
    "pcs_setpoint": "JP_ESS_PCS_ActivePowerSetPoint_HMI",
    "pcs_line_voltage": "", "pcs_line_frequency": "",
    # status of the AC breaker / contactor on the single line (value 1 = closed unless ",0" is added)
    "status_2q1": "", "status_fc41": "",
    # energy meters
    "em1_voltage": "JP_EnergyMeter1[0]", "em1_current": "JP_EnergyMeter1[1]", "em1_power": "JP_EnergyMeter1[3]",
    "em2_voltage": "JP_EnergyMeter2[0]", "em2_current": "JP_EnergyMeter2[1]", "em2_power": "JP_EnergyMeter2[3]",
    # commands (TAG, mode, milliseconds)   mode = pulse | held
    "cmd_pcs_start": "", "cmd_pcs_stop": "", "cmd_pcs_fault_clear": "",
    "cmd_k1": "", "cmd_k2": "", "cmd_k3": "", "cmd_k4": "",
    # breakers on the overview (value 1 = closed unless ",0" is added)
    "cb_dg1": "", "cb_ess1": "", "cb_pv1": "", "cb_lb1": "", "cb_lb2": "", "cb_ess2": "", "cb_pv2": "", "cb_dg2": "",
    # load contactors shown under LB1 / LB2 on the overview (value 1 = closed unless ",0" is added)
    "lb1_fan": "", "lb1_10kw": "", "lb1_15kw": "", "lb1_25kw": "",
    "lb2_fan": "", "lb2_10kw": "", "lb2_15kw": "", "lb2_25kw": "",
    # command tags for the LB status indicators (click = toggle). Blank = the status tag itself is toggled.
    "lb1_fan_cmd": "", "lb1_10kw_cmd": "", "lb1_15kw_cmd": "", "lb1_25kw_cmd": "",
    "lb2_fan_cmd": "", "lb2_10kw_cmd": "", "lb2_15kw_cmd": "", "lb2_25kw_cmd": "",
    # setpoints shown on the overview, and generator breakers (GB) under DG1 / DG2
    "pv1_setpoint": "PV1_Total_Setpoint", "pv2_setpoint": "PV2_Total_Setpoint", "gb_dg1": "", "gb_dg2": "", "gb_off_dg1": "", "gb_off_dg2": "", "l1l2_dg1": "", "l1l2_dg2": "", "run_volts": "300", "lb_pulse_ms": "1000",
    # air conditioners AC1-4: colour = red if fault tag, else green if run tag, else amber. Click toggles the cmd tag.
    "ac1_fault": "JP_ESS_Digital_In_Signals[8]", "ac1_run": "JP_ESS_Digital_In_Signals[7]", "ac1_cmd": "",
    "ac2_fault": "", "ac2_run": "", "ac2_cmd": "", "ac3_fault": "", "ac3_run": "", "ac3_cmd": "", "ac4_fault": "", "ac4_run": "", "ac4_cmd": "",
    "cmd_dg1_start": "", "cmd_dg1_stop": "", "cmd_dg1_gb_on": "", "cmd_dg1_gb_off": "",
    "cmd_dg2_start": "", "cmd_dg2_stop": "", "cmd_dg2_gb_on": "", "cmd_dg2_gb_off": "",
    "lb1_load_pulse": "", "lb2_load_pulse": "",
    # PV inverters: {n} = 1..pv_inv_count. Blank = Program:<program>.PVx_{n}_Data.Inverter_on_grid / PVx_{n}_Data.Active_Power_SetpointHMI (both program scope, setpoint is a DINT in whole kW)
    "pv1_inv_ongrid": "", "pv2_inv_ongrid": "", "pv1_inv_sp": "", "pv2_inv_sp": "",
    "lb_sched_off": "17:05", "lb_sched_on": "08:50", "lb_restore_limit_s": "3600", "lb_restore_gap_s": "60", "lb_sched_retry_s": "30", "lb_sched_verify_s": "40", "lb_restore_verify_s": "40", "lb_grace_s": "40",
    "pv_inv_count": "5", "pv_inv_max_kw": "15", "pv_step_kw": "5",
    # DG coolant temperature (degC) and fuel level (no unit): blank = GenSetN_Sig[135] / GenSetN_Sig[136] (controller scope)
    "dg1_coolant": "", "dg2_coolant": "", "dg1_fuel": "", "dg2_fuel": "",
    "dg_temp_warn": "90", "dg_temp_alarm": "95", "dg_temp_max": "120", "dg_fuel_max": "50", "dg_fuel_leak": "45",
    # solar irradiance (W/m2) for the sun on the overview: blank = Program:<program>.WeatherData.SOLAR
    "solar": "", "solar_max": "1200", "solar_night": "20",
    # alternative data (EMS_Input_Backup): ALT_Active = 1 while the EMS is fed from the backup source instead of the frozen meters.
    # Values are shown under DG2 / PV2 while it is active. scale: multiply the tag value to get kW.
    "alt_active": "ALT_Active", "alt_dg2": "ALT_DG2_Power", "alt_pv2": "ALT_PV2_Sum", "alt_dg2_scale": "1", "alt_pv2_scale": "1",
    "fuel_refuel_low": "25", "fuel_refuel_high": "35", "fuel_confirm_s": "10", "fuel_floor": "10", "fuel_min_gap_s": "3600",
    "program": "MainProgram",        # program scope used for the CBA_n / CBB_n feeder tags that are not in tags.txt
    # limits and behaviour
    "setpoint_min": "-30", "setpoint_max": "15",
    "pcs_zero_kw": "0.1",             # PCS output above this (kW, either sign) locks the contactors
    "locked_contactors": "1",         # e.g. "1" or "1,3"; blank = none locked
    "contactor_open_state": "35",     # BMSn_SystemStatus[0] value meaning the relay is open
    "bus_v_min": "50", "bus_f_min": "40",
    "net_green_kw": "0.5", "net_amber_kw": "2",
    "pulse_default_ms": "1000",
}

# overview assets, left to right: (key, label, breaker key, feeder, sign function key)
ASSETS = [
    ("DG1", "dg1", "CBA_5", "dg"), ("ESS1", "ess1", "CBA_4", "ess"), ("PV1", "pv1", "CBA_2", "pv"), ("LB1", "lb1", "CBA_1", "lb1"),
    ("LB2", "lb2", "CBB_1", "lb2"), ("PV2", "pv2", "CBB_2", "pv"), ("ESS2", "ess2", None, None), ("DG2", "dg2", "CBB_5", "dg"),
]


def split_tag(spec):
    """'TAG' or 'TAG, 0' -> (tag, closed_value) ; used for status tags."""
    parts = [p.strip() for p in (spec or "").split(",")]
    tag = parts[0] if parts else ""
    return tag, (parts[1] if len(parts) > 1 and parts[1] != "" else "1")


def parse_cmd(spec, default_ms):
    """'TAG, pulse, 1000' | 'TAG, held' | 'TAG' (-> pulse) | 'TAG, held, inv' -> dict or None"""
    parts = [p.strip() for p in (spec or "").split(",")]
    if not parts or not parts[0]:
        return None
    mode = parts[1].lower() if len(parts) > 1 and parts[1] else "pulse"
    ms = default_ms
    inv = False
    for x in parts[2:]:
        if x.lower() == "inv":
            inv = True
        else:
            try:
                ms = int(float(x))
            except ValueError:
                pass
    return {"tag": parts[0], "mode": mode, "ms": ms, "inv": inv}


class Dash:
    def __init__(self, section):
        c = dict(DASH_DEFAULTS)
        for k, v in (section or {}).items():
            if k in c:
                c[k] = re.sub(r"\[0+(\d)", r"[\1", v.strip())       # [08] -> [8]
        self.c = c
        self.num = lambda k: float(c[k])
        for pv in ("pv1", "pv2"):
            if not c[pv + "_inv_ongrid"]:
                c[pv + "_inv_ongrid"] = "Program:%s.%s_{n}_Data.Inverter_on_grid" % (c["program"], pv.upper())
            if not c[pv + "_inv_sp"]:
                c[pv + "_inv_sp"] = "Program:%s.%s_{n}_Data.Active_Power_SetpointHMI" % (c["program"], pv.upper())
        for dg, sig in (("dg1", "GenSet1"), ("dg2", "GenSet2")):
            if not c[dg + "_coolant"]:
                c[dg + "_coolant"] = "%s_Sig[135]" % sig                   # controller scope (no Program: prefix)
            if not c[dg + "_fuel"]:
                c[dg + "_fuel"] = "%s_Sig[136]" % sig
        if not c["solar"]:
            c["solar"] = "Program:%s.WeatherData.SOLAR" % c["program"]
        self.n_inv = max(1, int(float(c["pv_inv_count"] or 5)))
        self.locked = {int(x) for x in c["locked_contactors"].replace(";", ",").split(",") if x.strip().isdigit()}
        ms = int(float(c["pulse_default_ms"] or 1000))
        self.cmds = {}
        for name in ("pcs_start", "pcs_stop", "pcs_fault_clear", "k1", "k2", "k3", "k4",
                     "dg1_start", "dg1_stop", "dg1_gb_on", "dg1_gb_off", "dg2_start", "dg2_stop", "dg2_gb_on", "dg2_gb_off"):
            d = parse_cmd(c["cmd_" + name], ms)
            if d:
                self.cmds[name] = d

    def pv_tag(self, pv, kind, n):
        """kind 'ongrid' or 'sp'; pv 'pv1'/'pv2'; n 1-based."""
        return self.c["%s_inv_%s" % (pv.lower(), kind)].replace("{n}", str(n))

    # -- which PLC tags the dashboard needs (full path == configured text)
    def tag_names(self):
        c = self.c
        out = []

        def add(t):
            t = (t or "").split(",")[0].strip()
            if t and t not in out:
                out.append(t)
        for k in ("control_flag", "pcs_status", "pcs_output_power", "pcs_setpoint", "pcs_line_voltage", "pcs_line_frequency",
                  "status_2q1", "status_fc41", "em1_voltage", "em1_current", "em1_power", "em2_voltage", "em2_current", "em2_power"):
            add(c[k])
        for k in ("dg1", "ess1", "pv1", "lb1", "lb2", "ess2", "pv2", "dg2"):
            add(c["cb_" + k])
        for lb in ("lb1", "lb2"):
            for k in ("fan", "10kw", "15kw", "25kw"):
                add(c[lb + "_" + k])
                add(c[lb + "_" + k + "_cmd"])
        for k in ("pv1_setpoint", "pv2_setpoint", "gb_dg1", "gb_dg2", "gb_off_dg1", "gb_off_dg2", "l1l2_dg1", "l1l2_dg2"):
            add(c[k])
        for n in range(1, 5):
            for k in ("fault", "run", "cmd"):
                add(c["ac%d_%s" % (n, k)])
        for feeder in ("CBA_1", "CBA_2", "CBA_4", "CBA_5", "CBB_1", "CBB_2", "CBB_5"):
            for leaf in ("Total_active_power", "System_PhPh_Voltage", "Frequency"):
                add("%s_P_Data.%s" % (feeder, leaf))
        for pv in ("pv1", "pv2"):
            for n in range(1, self.n_inv + 1):
                add(self.pv_tag(pv, "ongrid", n))
                add(self.pv_tag(pv, "sp", n))       # read back too (DINT, kW x 10)
        add(c["solar"])
        for k in ("alt_active", "alt_dg2", "alt_pv2"):
            add(c[k])
        for dg in ("dg1", "dg2"):
            add(c[dg + "_coolant"])
            add(c[dg + "_fuel"])
        add("JP_EnergyMeter2[3]")
        for n in range(1, 5):
            for i in (0, 1, 3, 5, 6, 9):
                add("JP_ESS_BMS%d_SystemData[%d]" % (n, i))
            add("JP_ESS_BMS%d_SystemStatus[0]" % n)
        return out

    def path(self, name):
        """PLC path to read for a dashboard tag name (feeder tags are program scoped)."""
        if re.match(r"^CB[AB]_\d+_P_Data\.", name) and self.c["program"]:
            return "Program:%s.%s" % (self.c["program"], name)
        return name

    def toggle_tag(self, tid):
        """tid like 'lb1_fan' or 'ac2' -> tag that gets toggled, or ''."""
        c = self.c
        if tid == "control":
            return split_tag(c["control_flag"])[0]
        if tid in ("ac1", "ac2", "ac3", "ac4"):
            return split_tag(c[tid + "_cmd"])[0]
        if tid in self.toggle_ids_lb:
            return split_tag(c[tid + "_cmd"])[0]       # no fallback: a blank command tag disables the click
        return ""

    toggle_ids_lb = ["%s_%s" % (a, b) for a in ("lb1", "lb2") for b in ("fan", "10kw", "15kw", "25kw")]

    def write_tags(self):
        return [d["tag"] for d in self.cmds.values()] + ([self.c["pcs_setpoint"]] if self.c["pcs_setpoint"] else [])

    # -- derived values for the page. raw = {lowercase tag: number}
    def compute(self, raw):
        c = self.c
        g = lambda t: raw.get(((t or "").split(",")[0].strip()).lower()) if t else None
        e = g("JP_EnergyMeter2[3]")
        e = e if e is not None else 0

        def feeder(f):
            return (g("%s_P_Data.Total_active_power" % f), g("%s_P_Data.System_PhPh_Voltage" % f), g("%s_P_Data.Frequency" % f))

        sign = {                                   # same rules as apply_sign_rules
            "dg": lambda p: p, "pv": lambda p: p, "ess": lambda p: p + e,
            "lb1": lambda p: -p, "lb2": lambda p: -(p + e),
        }
        assets = {}
        vs, fs, psum, any_p = [], [], 0.0, False
        gsum, lsum = 0.0, 0.0                      # total generation (positive assets) and total load (negative assets)
        for key, ck, feeder_name, kind in ASSETS:
            a = {"name": key, "feeder": feeder_name, "p": None, "v": None, "f": None, "cb": None}
            tag, closed = split_tag(c["cb_" + ck])
            cv = g(tag) if tag else None
            if cv is not None:
                a["cb"] = 1 if str(int(cv)) == closed else 0
            if feeder_name:
                p, v, f = feeder(feeder_name)
                a["p"] = None if p is None else (round(sign[kind](p), 3) or 0.0)
                a["v"], a["f"] = v, f
            if a["cb"] == 0:
                a["p"] = 0.0 if feeder_name else None
            else:
                live = (a["v"] is not None and a["v"] >= self.num("bus_v_min")) or (a["f"] is not None and a["f"] >= self.num("bus_f_min"))
                if live and a["cb"] != 0:
                    if a["v"] is not None and a["v"] >= self.num("bus_v_min"):
                        vs.append(a["v"])
                    if a["f"] is not None and a["f"] >= self.num("bus_f_min"):
                        fs.append(a["f"])
                if a["p"] is not None:
                    psum += a["p"]
                    if a["p"] > 0:
                        gsum += a["p"]
                    else:
                        lsum += a["p"]
                    any_p = True
            assets[key] = a
        sp_tag = {"ESS1": c["pcs_setpoint"], "PV1": c["pv1_setpoint"], "PV2": c["pv2_setpoint"]}
        for nm, tg in sp_tag.items():
            assets[nm]["sp"] = g(tg) if tg else None
        for nm in ("PV1", "PV2"):
            inv = []
            for n in range(1, self.n_inv + 1):
                v = g(self.pv_tag(nm, "ongrid", n))
                inv.append(None if v is None else (1 if v > 0.5 else 0))
            assets[nm]["inv"] = inv
        for nm in ("DG1", "DG2"):
            assets[nm]["temp"] = g(c[nm.lower() + "_coolant"])
            assets[nm]["fuel"] = g(c[nm.lower() + "_fuel"])
        for nm, k in (("DG1", "gb_dg1"), ("DG2", "gb_dg2")):
            # GB: closed when the ON flag is 1, open when the OFF flag is 1, otherwise unknown
            on_t, off_t = split_tag(c[k])[0], split_tag(c["gb_off_" + nm.lower()])[0]
            on_v, off_v = (g(on_t) if on_t else None), (g(off_t) if off_t else None)
            assets[nm]["gb"] = 1 if (on_v or 0) else 0 if (off_v or 0) else None
            # engine: running when the L1-L2 voltage is above run_volts, stopped when it is 0, otherwise unknown
            lt = split_tag(c["l1l2_" + nm.lower()])[0]
            lv = g(lt) if lt else None
            assets[nm]["run"] = None if lv is None else 1 if lv > self.num("run_volts") else 0 if lv == 0 else None
        bus = {"v": (sum(vs) / len(vs)) if vs else None, "f": (sum(fs) / len(fs)) if fs else None,
               "energised": bool(vs or fs), "net": (round(psum, 3) or 0.0) if any_p else None,
               "gen": (round(gsum, 3) or 0.0) if any_p else None, "load": (round(lsum, 3) or 0.0) if any_p else None,
               "net_green": self.num("net_green_kw"), "net_amber": self.num("net_amber_kw")}
        if not bus["energised"]:
            known = [a for a in assets.values() if a["v"] is not None]
            if not known:
                bus["energised"] = None            # no voltage data at all
        # control mode
        flag = g(c["control_flag"]) if c["control_flag"] else None
        control = None if flag is None else ("EMS" if str(int(flag)) == str(c["control_flag_ems_value"]).strip() else "HMI")
        # PCS
        st = g(c["pcs_status"])
        stw = int(st) if st is not None else None
        bit = lambda n: bool(stw is not None and (stw >> n) & 1)
        pstate = None
        if stw is not None:
            pstate = "fault" if bit(3) else "run" if bit(2) else "ready" if bit(1) else "stop"
        pw = g(c["pcs_output_power"])
        pw = None if pw is None else (-pw or 0.0)          # inverted once, same as the Live trends tab
        pcs = {"state": pstate, "p": pw, "setpoint": g(c["pcs_setpoint"]), "v": g(c["pcs_line_voltage"]), "f": g(c["pcs_line_frequency"]),
               "status": stw}
        # single line statuses
        def stat(spec):
            tag, closed = split_tag(spec)
            v = g(tag) if tag else None
            return None if v is None else (1 if str(int(v)) == closed else 0)
        sld = {"q1": stat(c["status_2q1"]), "fc41": stat(c["status_fc41"])}
        em = {}
        for n in (1, 2):
            em["em%d" % n] = {"v": g(c["em%d_voltage" % n]), "i": g(c["em%d_current" % n]), "p": g(c["em%d_power" % n])}
        loads = {}
        for lb in ("lb1", "lb2"):
            loads[lb.upper()] = [{"id": lb + "_" + k, "k": lbl, "s": stat(c[lb + "_" + k]), "t": bool(self.toggle_tag(lb + "_" + k))}
                                 for k, lbl in (("fan", "Fan"), ("10kw", "10 kW"), ("15kw", "15 kW"), ("25kw", "25 kW"))]
        acs = []
        for n in range(1, 5):
            ft, rt = split_tag(c["ac%d_fault" % n])[0], split_tag(c["ac%d_run" % n])[0]
            fv, rv = (g(ft) if ft else None), (g(rt) if rt else None)
            if not ft and not rt:
                st = None
            else:
                st = 0 if (fv or 0) else 1 if (rv or 0) else 2        # red / green / amber
            acs.append({"n": n, "s": st, "t": bool(self.toggle_tag("ac%d" % n))})
        # ESS / contactors
        open_val = c["contactor_open_state"]
        ess = []
        zero = self.num("pcs_zero_kw")
        why = None
        if pw is None:
            why = "PCS output unknown"
        elif abs(pw) > zero:
            why = "PCS output is %+.1f kW (must be 0)" % pw
        for n in range(1, 5):
            gv = lambda i: g("JP_ESS_BMS%d_SystemData[%d]" % (n, i))
            s0 = g("JP_ESS_BMS%d_SystemStatus[0]" % n)
            if s0 is None:
                cs = None
            else:
                cs = 0 if str(int(s0)) == open_val else 1
            mode = None
            if s0 is not None:
                mode = {1: "charging", 2: "discharging", 3: "float"}.get(int(s0), "open" if cs == 0 else "idle")
            ess.append({"n": n, "sv": gv(0), "sc": gv(1), "soc": gv(3), "maxv": gv(5), "minv": gv(6), "maxt": gv(9),
                        "state": s0, "contactor": cs, "mode": mode,
                        "configured": ("k%d" % n) in self.cmds, "disabled": n in self.locked,
                        "lock": ("Disabled in the configuration" if n in self.locked else why)})
        av = g(c["alt_active"])
        alt = {"active": None if av is None else av > 0.5, "dg2": None, "pv2": None, "since": None}
        for nm, k in (("DG2", "dg2"), ("PV2", "pv2")):
            v = g(c["alt_" + k])
            if v is not None:
                try:
                    v = round(v * float(c["alt_%s_scale" % k] or 1), 3)
                except ValueError:
                    pass
            alt[k] = v
            assets[nm]["alt"] = v if alt["active"] else None
        return {"assets": [assets[k[0]] for k in ASSETS], "alt": alt, "bus": bus, "control": control, "pcs": pcs, "sld": sld, "em": em,
                "ess": ess, "interlock": why, "loads": loads, "ac": acs,
                "solar": g(c["solar"]),
                "cfg": {"solar_max": self.num("solar_max"), "solar_night": self.num("solar_night"), "dg_temp_warn": self.num("dg_temp_warn"), "dg_temp_alarm": self.num("dg_temp_alarm"), "dg_temp_max": self.num("dg_temp_max"),
                        "dg_fuel_max": self.num("dg_fuel_max"), "dg_fuel_leak": self.num("dg_fuel_leak"),
                        "pv_inv_max_kw": self.num("pv_inv_max_kw"), "pv_step_kw": self.num("pv_step_kw"), "setpoint_min": self.num("setpoint_min"), "setpoint_max": self.num("setpoint_max"),
                        "cmds": sorted(self.cmds.keys()), "setpoint_tag": bool(c["pcs_setpoint"])}}


class WriteJob:
    def __init__(self, items, pulse=None):
        self.items = items          # [(tag, value)]
        self.pulse = pulse          # (tag, ms) -> write False after ms
        self.done = threading.Event()
        self.ok = False
        self.error = ""
        self.written = []           # tags written successfully so far (for partial-failure reports)


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------

class Store:
    def __init__(self, history_rows, dp):
        self.lock = threading.Lock()
        self.rows = collections.deque(maxlen=history_rows)   # [seq, t, v0, v1, ...]
        self.names = []
        self.seq = 0
        self.epoch = time.time()
        self.status = {"connected": False, "ip": "", "message": "starting"}
        self.active = {}        # id -> {id, text, since}
        self.events = collections.deque(maxlen=500)
        self.dp = dp
        self.dash = None
        self.raw = {}
        self.jobs = collections.deque()      # WriteJob waiting for the poll thread
        self.lbauto = None

    def event(self, t, text, state="event"):
        with self.lock:
            self.events.append({"t": t, "text": text, "state": state})

    def set_dash(self, d, raw=None):
        with self.lock:
            self.dash = d
            if raw is not None:
                self.raw = raw

    def add(self, t, valmap):
        with self.lock:
            for n in valmap:
                if n not in self.names:
                    self.names.append(n)
            self.seq += 1
            row = [self.seq, t] + [valmap.get(n) for n in self.names]
            self.rows.append(row)

    def set_status(self, connected, ip, message=""):
        with self.lock:
            self.status = {"connected": connected, "ip": ip, "message": message}

    def snapshot(self, since):
        with self.lock:
            reset = since > self.seq
            if reset:
                since = 0
            out = []
            for r in reversed(self.rows):
                if r[0] <= since:
                    break
                out.append(r)
            out.reverse()
            return {
                "seq": self.seq, "reset": reset, "names": list(self.names), "rows": out,
                "status": dict(self.status),
                "alerts": {"active": list(self.active.values()), "events": list(self.events)},
                "dash": self.dash,
                "history": self.rows.maxlen,
            }


class Alerts:
    """Debounced rule checks on the corrected values."""

    def __init__(self, store, cfg):
        self.store = store
        self.n = cfg["debounce"]
        self.cfg = cfg
        self.count = {}
        self.prev = {}

    def _set(self, aid, bad, text, t):
        c = self.count.get(aid, 0)
        c = c + 1 if bad else 0
        self.count[aid] = c
        st = self.store
        with st.lock:
            if bad and c >= self.n and aid not in st.active:
                st.active[aid] = {"id": aid, "text": text, "since": t}
                st.events.append({"t": t, "text": text, "state": "raised"})
            elif not bad and aid in st.active:
                a = st.active.pop(aid)
                st.events.append({"t": t, "text": a["text"], "state": "cleared after %d s" % round(t - a["since"])})

    def check_dash(self, d, t):
        """Alarms and change events derived from the dashboard values (no extra tags)."""
        if not d:
            return
        pcs = d["pcs"]
        self._set("pcs_fault", pcs["state"] == "fault", "PCS fault", t)
        net, bus = d["bus"]["net"], d["bus"]
        if net is not None:
            self._set("net_power", abs(net) > bus["net_amber"], "Net power flow out of range: %+.2f kW" % net, t)
        self._set("bus_dead", bus["energised"] is False, "AC busbar de-energised", t)
        prev, ev = self.prev, []

        def chg(key, val, text):
            if val is None:
                return
            if key in prev and prev[key] != val:
                ev.append(text)
            prev[key] = val
        chg("control", d["control"], "Control changed to %s" % d["control"])
        chg("pcs", pcs["state"], "PCS state: %s" % (pcs["state"] or "").upper())
        for a in d["assets"]:
            if a["cb"] is not None:
                chg("cb_" + a["name"], a["cb"], "Breaker %s (%s) %s" % (a["feeder"] or "", a["name"], "CLOSED" if a["cb"] else "OPEN"))
        for k, lbl in (("q1", "2Q1"), ("fc41", "FC4.1")):
            if d["sld"][k] is not None:
                chg("sld_" + k, d["sld"][k], "%s %s" % (lbl, "CLOSED" if d["sld"][k] else "OPEN"))
        for e in d["ess"]:
            if e["contactor"] is not None:
                chg("k%d" % e["n"], e["contactor"], "Contactor K%d %s" % (e["n"], "CLOSED" if e["contactor"] else "OPEN"))
        for text in ev:
            self.store.event(t, text, "event")

    def check(self, vals, lower, t):
        c = self.cfg
        dg = lower.get("cba_5_p_data.total_active_power")
        v = vals.get(dg) if dg else None
        if v is not None:
            self._set("dg1_reverse", v < c["dg1_reverse_below"],
                      "DG1 reverse power: %.2f" % v, t)
        for feeder, label in (("cba_1", "LB1"), ("cba_2", "PV1"), ("cba_4", "ESS"), ("cba_5", "DG1")):
            col = lower.get(feeder + "_p_data.frequency")
            f = vals.get(col) if col else None
            if f is None:
                continue
            bad = f >= c["freq_ignore_below"] and (f < c["freq_low"] or f > c["freq_high"])
            self._set("freq_" + feeder, bad, "%s frequency out of range: %.3f Hz" % (label, f), t)



class AltMon:
    """Runs on the poll thread: tells the page when the EMS is being fed alternative data (ALT_Active) and logs when it starts and ends
    (Alarms & events and the audit log). An unreadable ALT_Active keeps the last state, so one failed read never ends it."""

    def __init__(self, store, audit):
        self.store, self.audit = store, audit
        self.active, self.t0, self.since = None, 0.0, None

    @staticmethod
    def _dur(sec):
        sec = int(round(sec))
        return "%d min %d s" % (sec // 60, sec % 60) if sec >= 60 else "%d s" % sec

    def _say(self, text, new):
        self.audit.info("server | altmon | EMS inputs | | -> %s | OK | %s", new, text)
        self.store.event(local_clock_seconds(), text, "event")

    def tick(self, d, now):
        a = d.get("alt")
        if a is None:
            return
        act = a.get("active")
        if act is not None and act != self.active:
            fmt = lambda v: "-" if v is None else "%.1f kW" % v
            if act:
                self.t0, self.since = now, local_clock_seconds()
                self._say("Alternative data active (DG2 %s, PV2 %s)%s" % (fmt(a.get("dg2")), fmt(a.get("pv2")),
                          " - already active when the plotter started" if self.active is None else ""), "ACTIVE")
            elif self.active:
                self._say("Alternative data ended after %s" % self._dur(now - self.t0), "ENDED")
                self.since = None
            self.active = act
        a["since"] = self.since if self.active else None


class DgMon:
    """Runs on the poll thread: DG coolant warning / alarm and the daily refuel counter.
    Refuel = fuel level falls to fuel_refuel_low or below (armed), then rises to fuel_refuel_high or above,
    each held for fuel_confirm_s seconds. Counts are per DG, per calendar day (server clock), kept in logs/dg_refuel_state.json,
    and every refuel is appended to logs/dg_refuel_events.csv and to the Alarms & events list.
    A level below fuel_floor is a bad reading (ignored, never arms), and a new refuel within fuel_min_gap_s of the previous one
    on the same DG is ignored. The CSV row is written once the level stops rising so it can include the peak level."""

    def __init__(self, dash, store, audit, log_dir, log):
        c = dash.c
        self.store, self.audit, self.log = store, audit, log
        num = lambda k, d: LbAuto._num(c.get(k), d)
        self.warn, self.alarm = num("dg_temp_warn", 90), num("dg_temp_alarm", 95)
        self.low, self.high, self.confirm = num("fuel_refuel_low", 25), num("fuel_refuel_high", 35), num("fuel_confirm_s", 10)
        self.floor, self.gap = num("fuel_floor", 10), num("fuel_min_gap_s", 3600)
        self.settle_s, self.max_track_s = 120, 1800
        self.state_path = os.path.join(log_dir, "dg_refuel_state.json")
        self.csv_path = os.path.join(log_dir, "dg_refuel_events.csv")
        self.st = {"counts": {}, "armed": {"DG1": None, "DG2": None},      # armed: None or the lowest level seen since arming
                   "last": {}, "pending": {}}                              # last: time of the last counted refuel; pending: refuel still being tracked for its peak
        try:
            with open(self.state_path, encoding="utf-8") as f:
                loaded = json.load(f)
            for k in self.st:
                if k in loaded:
                    self.st[k] = loaded[k]
        except (OSError, ValueError):
            pass
        self.rt = {dg: {"since_low": None, "since_high": None, "hot": 0, "level": None} for dg in ("DG1", "DG2")}

    @staticmethod
    def _day(now):
        return time.strftime("%Y-%m-%d", time.localtime(now))

    def _save(self):
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.st, f)
            os.replace(tmp, self.state_path)
        except OSError as exc:
            self.log.warning("Could not save %s: %s", self.state_path, exc)

    CSV_HEADER = "time,dg,lowest_level,level_after,peak_level,refuels_today\n"

    def _csv(self, now, dg, low, after, peak, n):
        try:
            if os.path.isfile(self.csv_path):
                with open(self.csv_path, encoding="utf-8") as f:
                    first = f.readline()
                if first != self.CSV_HEADER:                                  # older layout: keep it aside, start a new file
                    old = os.path.join(os.path.dirname(self.csv_path), "dg_refuel_events_v1.csv")
                    if not os.path.exists(old):
                        os.replace(self.csv_path, old)
            new = not os.path.isfile(self.csv_path)
            with open(self.csv_path, "a", encoding="utf-8") as f:
                if new:
                    f.write(self.CSV_HEADER)
                f.write("%s,%s,%.1f,%.1f,%.1f,%d\n" % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), dg, low, after, peak, n))
        except OSError:
            pass

    def _track(self, dg, fuel, now):
        """follow a counted refuel until the level stops rising, then write its CSV row with the peak level"""
        pd = self.st["pending"].get(dg)
        if not pd:
            return
        if fuel is not None and fuel > pd["peak"] + 0.2:
            pd["peak"], pd["rise_t"] = fuel, now
        done = now - pd["rise_t"] >= self.settle_s or now - pd["t"] >= self.max_track_s or (fuel is not None and fuel < pd["peak"] - 2)
        if not done:
            return
        del self.st["pending"][dg]
        self._save()
        self._csv(pd["t"], dg, pd["low"], pd["after"], pd["peak"], pd["n"])
        text = "%s refuel finished: level %.1f -> %.1f (peak %.1f)" % (dg, pd["low"], pd["after"], pd["peak"])
        self.audit.info("server | dgmon | %s | | -> %s | OK | %s", dg, round(pd["peak"], 2), text)
        self.store.event(local_clock_seconds(), text, "event")

    def _active(self, aid, text, on, clear_text=None):
        """raise / clear an entry in the active alarm list (same shape the Alarms tab already shows)"""
        t = local_clock_seconds()
        with self.store.lock:
            if on and aid not in self.store.active:
                self.store.active[aid] = {"id": aid, "text": text, "since": t}
                self.store.events.append({"t": t, "text": text, "state": "raised"})
            elif not on and aid in self.store.active:
                a = self.store.active.pop(aid)
                self.store.events.append({"t": t, "text": a["text"], "state": "cleared after %d s" % round(t - a["since"])})

    def tick(self, d, now):
        for a in d["assets"]:
            dg = a["name"]
            if dg not in self.rt:
                continue
            r = self.rt[dg]
            temp, fuel = a.get("temp"), a.get("fuel")
            # --- coolant: warning >= warn, alarm >= alarm (3 polls in a row, 2 degC to clear)
            if temp is not None:
                r["hot"] = r["hot"] + 1 if temp >= self.warn else 0
                lvl = "alarm" if temp >= self.alarm else "warn" if temp >= self.warn else None
                if r["hot"] >= 3 or (lvl is None and temp < self.warn - 2):
                    if lvl == "alarm":
                        self._active("dgtemp_w_" + dg, "", False)
                        self._active("dgtemp_a_" + dg, "HIGH PRIORITY: %s coolant temperature %.0f \u00b0C (alarm at %.0f)" % (dg, temp, self.alarm), True)
                    elif lvl == "warn":
                        if "dgtemp_a_" + dg not in self.store.active or temp < self.alarm - 2:
                            self._active("dgtemp_a_" + dg, "", False)
                        self._active("dgtemp_w_" + dg, "%s coolant temperature high: %.0f \u00b0C (warning at %.0f)" % (dg, temp, self.warn), True)
                    else:
                        self._active("dgtemp_w_" + dg, "", False)
                        self._active("dgtemp_a_" + dg, "", False)
            # --- refuel counter
            if fuel is None or fuel < self.floor:                  # no reading / bad reading: never arms, never counts
                r["since_low"] = r["since_high"] = None
                self._track(dg, None, now)
                continue
            self._track(dg, fuel, now)
            arm = self.st["armed"].get(dg)
            if arm is None:
                r["since_high"] = None
                if fuel <= self.low:
                    r["since_low"] = r["since_low"] or now
                    if now - r["since_low"] >= self.confirm:
                        self.st["armed"][dg] = fuel
                        r["since_low"] = None
                        self._save()
                else:
                    r["since_low"] = None
            else:
                r["since_low"] = None
                if fuel < arm:
                    self.st["armed"][dg] = arm = fuel
                if fuel >= self.high:
                    r["since_high"] = r["since_high"] or now
                    if now - r["since_high"] >= self.confirm:
                        self.st["armed"][dg] = None
                        r["since_high"] = None
                        last = self.st["last"].get(dg)
                        if last is not None and now - last < self.gap:
                            text = "%s level rise to %.1f ignored: %d min after the previous refuel (minimum gap %d min)" % (dg, fuel, round((now - last) / 60), round(self.gap / 60))
                            self.audit.info("server | dgmon | %s | | -> %s | SKIPPED | %s", dg, round(fuel, 2), text)
                            self.store.event(local_clock_seconds(), text, "event")
                            self._save()
                            continue
                        day = self.st["counts"].setdefault(self._day(now), {})
                        day[dg] = day.get(dg, 0) + 1
                        for old in sorted(self.st["counts"])[:-60]:
                            del self.st["counts"][old]
                        self.st["last"][dg] = now
                        self.st["pending"][dg] = {"t": now, "low": float(arm), "after": float(fuel), "peak": float(fuel), "rise_t": now, "n": day[dg]}
                        self._save()
                        text = "%s refuel detected: lowest level %.1f -> %.1f (refuel %d today)" % (dg, arm, fuel, day[dg])
                        self.audit.info("server | dgmon | %s | | -> %s | OK | %s", dg, round(fuel, 2), text)
                        self.store.event(local_clock_seconds(), text, "event")
                else:
                    r["since_high"] = None

    def view(self, now):
        day = self.st["counts"].get(self._day(now), {})
        return {dg: {"n": day.get(dg, 0), "armed": self.st["armed"].get(dg) is not None} for dg in ("DG1", "DG2")}

# --------------------------------------------------------------------------
# Poll thread
# --------------------------------------------------------------------------

def local_clock_seconds():
    """Epoch seconds shifted by the local UTC offset, so the browser (which
    shows these as UTC) displays this PC's wall-clock time."""
    now = time.time()
    return now + time.localtime(now).tm_gmtoff


def run_job(plc, job, stop, log):
    """Executed on the poll thread (the only thread that touches the PLC connection)."""
    try:
        for tag, value in job.items:
            res = plc.write((tag, value))
            r = res[0] if isinstance(res, list) else res
            if getattr(r, "error", None):
                raise RuntimeError("%s: %s" % (tag, r.error))
            job.written.append(tag)
        if job.pulse:
            tag, ms = job.pulse
            stop.wait(ms / 1000.0)
            res = plc.write((tag, False))
            r = res[0] if isinstance(res, list) else res
            if getattr(r, "error", None):
                raise RuntimeError("reset failed: %s" % r.error)
        job.ok = True
    except Exception as exc:  # noqa
        job.error = str(exc)[:120]
        log.warning("Write failed: %s", exc)
    finally:
        job.done.set()


class LbAuto:
    """Load-bank automation (runs on the poll thread):
      * daily schedule: one bank's 10 kW step OFF at lb_sched_off, the same step ON again at lb_sched_on (EMS in control only);
        the bank alternates every night between the banks whose schedule box is ticked
      * tracking of unexpected load-step drops (feedback 0 while the command is still 1), counted per day
      * optional auto-restore of a dropped 15 kW / 10 kW step (limits and preconditions below)
    Both options are per-bank check boxes on the page and are remembered in a small state file."""

    STEPS = ("15kw", "10kw")          # restore order

    def __init__(self, dash, store, audit, log_dir, log):
        c = dash.c
        self.dash, self.store, self.audit, self.log = dash, store, audit, log
        self.lock = threading.Lock()
        self.state_path = os.path.join(log_dir, "lb_auto_state.json")
        self.csv_path = os.path.join(log_dir, "lb_deload_events.csv")
        self.t_off = self._hhmm(c["lb_sched_off"], (17, 5))
        self.t_on = self._hhmm(c["lb_sched_on"], (8, 50))
        self.limit_s = self._num(c["lb_restore_limit_s"], 3600)
        self.gap_s = self._num(c["lb_restore_gap_s"], 60)
        self.retry_s = self._num(c["lb_sched_retry_s"], 30)
        self.sched_verify_s = self._num(c["lb_sched_verify_s"], 40)
        self.restore_verify_s = self._num(c["lb_restore_verify_s"], 40)
        self.grace_s = self._num(c["lb_grace_s"], 40)
        self.pulse_ms = int(self._num(c["lb_pulse_ms"], 1000))
        self.st = {"auto": {"LB1": False, "LB2": False}, "sched": {"LB1": False, "LB2": False}, "bank": None,
                   "done": {}, "counts": {}, "restored": {}, "next": "LB1"}
        try:
            with open(self.state_path, encoding="utf-8") as f:
                loaded = json.load(f)
            for k in self.st:
                if k in loaded:
                    self.st[k] = loaded[k]
        except (OSError, ValueError):
            pass
        self.rt = {lb: {s: {"cmd": None, "grace": 0.0, "armed": False, "bad": 0, "dropped": False, "want": False,
                            "verify": 0.0, "blocked": False} for s in self.STEPS} for lb in ("LB1", "LB2")}
        self.last_restore = {"LB1": 0.0, "LB2": 0.0}
        self.seq = None

    # -- small helpers
    @staticmethod
    def _num(v, default):
        try:
            return float(v)
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def _hhmm(v, default):
        try:
            h, m = str(v).strip().split(":")
            return int(h), int(m)
        except ValueError:
            return default

    def _save(self):
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.st, f)
            os.replace(tmp, self.state_path)
        except OSError as exc:
            self.log.warning("Could not save %s: %s", self.state_path, exc)

    def _csv(self, now, lb, step, action):
        try:
            new = not os.path.isfile(self.csv_path)
            with open(self.csv_path, "a", encoding="utf-8") as f:
                if new:
                    f.write("time,bank,step,action,deloads_today_step\n")
                f.write("%s,%s,%s,%s,%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), lb, step, action,
                                              self._count(now, lb, step)))
        except OSError:
            pass

    def _day(self, now):
        return time.strftime("%Y-%m-%d", time.localtime(now))

    def _count(self, now, lb, step):
        return self.st["counts"].get(self._day(now), {}).get(lb, {}).get(step.replace("kw", ""), 0)

    def _say(self, now, text, kind="event", lb="", tag="", new="", result="OK"):
        self.audit.info("server | lbauto | %s | | -> %s | %s | %s", tag or lb, new, result, text)
        self.store.event(local_clock_seconds(), text, kind)

    # -- called from the HTTP thread
    def set_flag(self, lb, what, value):
        with self.lock:
            self.st[what][lb] = bool(value)
            self._save()

    def view(self, now=None):
        now = now or time.time()
        out = {}
        with self.lock:
            for lb in ("LB1", "LB2"):
                out[lb] = {"auto": bool(self.st["auto"][lb]), "sched": bool(self.st["sched"][lb]),
                           "d15": self._count(now, lb, "15kw"), "d10": self._count(now, lb, "10kw")}
            out["plan"] = self.plan(datetime.datetime.fromtimestamp(now))[0]
        return out

    # -- data access
    def _fb(self, d, lb, step):
        for x in (d.get("loads") or {}).get(lb, []):
            if x["id"] == "%s_%s" % (lb.lower(), step):
                return x["s"]
        return None

    def _cmd(self, raw, lb, step):
        tag = split_tag(self.dash.c["%s_%s_cmd" % (lb.lower(), step)])[0]
        v = raw.get(tag.lower()) if tag else None
        return None if v is None else (1 if v else 0)

    def _pulse_tag(self, lb):
        return split_tag(self.dash.c["%s_load_pulse" % lb.lower()])[0]

    def _write(self, plc, stop, lb, step, value):
        """Command tag, then pulse the bank's load control signal (same as the page's toggle). Returns (ok, error)."""
        tag = split_tag(self.dash.c["%s_%s_cmd" % (lb.lower(), step)])[0]
        pt = self._pulse_tag(lb)
        if not tag:
            return False, "command tag for %s %s is not configured" % (lb, step)
        items, pulse = [(tag, bool(value))], None
        if pt:
            items.append((pt, True))
            pulse = (pt, self.pulse_ms)
        job = WriteJob(items, pulse)
        run_job(plc, job, stop, self.log)
        return job.ok, job.error

    # -- main entry, once per poll
    def tick(self, plc, stop, d, raw, now_dt, now):
        if not d:
            return
        with self.lock:
            for lb in ("LB1", "LB2"):
                for step in self.STEPS:
                    self._detect(d, raw, lb, step, now)
            for lb in ("LB1", "LB2"):
                self._restore(plc, stop, d, raw, lb, now)
            self._schedule(plc, stop, d, raw, now_dt, now)
            if self.seq is None:
                self._plan_log(now_dt, now)

    # -- unexpected drop detection (always on)
    def _detect(self, d, raw, lb, step, now):
        r = self.rt[lb][step]
        cmd, fb = self._cmd(raw, lb, step), self._fb(d, lb, step)
        label = "%s %s" % (lb, step.replace("kw", " kW"))
        aid = "lbdrop_%s_%s" % (lb, step)
        if cmd is None or fb is None:
            r["bad"] = 0
            return
        if cmd != r["cmd"]:                       # command changed (HMI, schedule or restore): give the bank time to follow
            r["cmd"] = cmd
            r["grace"] = now + self.grace_s
            r["armed"], r["bad"] = False, 0
        if cmd == 0:
            r["armed"], r["bad"], r["dropped"], r["want"] = False, 0, False, False
            self._clear_alarm(aid, now)
            return
        if fb == 1:
            if now >= r["grace"]:
                r["armed"] = True
            r["bad"], r["dropped"], r["want"], r["blocked"] = 0, False, False, False
            self._clear_alarm(aid, now)
            return
        if not r["armed"] or now < r["grace"]:
            return
        r["bad"] += 1
        if r["bad"] >= 2 and not r["dropped"]:
            r["dropped"], r["armed"], r["want"] = True, False, True
            day = self.st["counts"].setdefault(self._day(now), {}).setdefault(lb, {"15": 0, "10": 0})
            day[step.replace("kw", "")] = day.get(step.replace("kw", ""), 0) + 1
            for old in sorted(self.st["counts"])[:-60]:
                del self.st["counts"][old]
            self._save()
            self._csv(now, lb, step, "deload")
            self._say(now, "%s step dropped without a command (feedback 0, command still 1). Today: %d" % (label, day[step.replace("kw", "")]),
                      "event", lb, "", "", "DETECTED")
            if step == "10kw":
                with self.store.lock:
                    self.store.active[aid] = {"id": aid, "text": "HIGH PRIORITY: %s dropped without a command" % label, "since": local_clock_seconds()}

    def _clear_alarm(self, aid, now):
        with self.store.lock:
            a = self.store.active.pop(aid, None)
            if a:
                self.store.events.append({"t": local_clock_seconds(), "text": a["text"], "state": "cleared after %d s" % round(local_clock_seconds() - a["since"])})

    # -- optional auto-restore
    def _restore(self, plc, stop, d, raw, lb, now):
        auto = self.st["auto"].get(lb)
        for step in self.STEPS:
            r = self.rt[lb][step]
            label = "%s %s" % (lb, step.replace("kw", " kW"))
            if r["verify"] and now >= r["verify"]:                   # did the feedback come back after our restore?
                r["verify"] = 0.0
                if self._fb(d, lb, step) != 1:
                    self._say(now, "%s auto-restore: feedback did not return to 1 within %d s" % (label, self.restore_verify_s), "failed", lb, "", "", "FAILED")
                    self._csv(now, lb, step, "restore_no_feedback")
            if not r["want"]:
                continue
            if not auto:
                r["want"] = False                                    # tracking only
                continue
            why = None
            if (d.get("bus") or {}).get("energised") is not True:
                why = "AC busbar is not energised"
            elif self._fb(d, lb, "fan") != 1:
                why = "fan feedback is not on"
            else:
                cb = next((a["cb"] for a in d.get("assets", []) if a["name"] == lb), None)
                if cb == 0:
                    why = "bank breaker is open"
            key = "%s_%s" % (lb, step)
            last = self.st["restored"].get(key, 0)
            if why is None and now - last < self.limit_s:
                why = "limit of 1 restore per step per hour (last %s)" % time.strftime("%H:%M:%S", time.localtime(last))
            if why:
                r["want"] = False
                self._say(now, "%s auto-restore blocked: %s" % (label, why), "event", lb, "", "", "BLOCKED")
                self._csv(now, lb, step, "restore_blocked")
                continue
            if now - self.last_restore[lb] < self.gap_s:
                continue                                              # wait: never restore two steps together
            ok, err = self._write(plc, stop, lb, step, True)
            if ok:
                self.st["restored"][key] = now
                self.last_restore[lb] = now
                r["want"], r["verify"], r["grace"], r["armed"], r["bad"] = False, now + self.restore_verify_s, now + self.grace_s, False, 0
                self._save()
                self._csv(now, lb, step, "restored")
                self._say(now, "%s restored automatically (command set to 1 and load control signal pulsed)" % label, "command", lb, "", "1", "OK")
            else:
                r["want"] = False
                self._say(now, "%s auto-restore FAILED: %s" % (label, err), "failed", lb, "", "1", "FAILED")
                self._csv(now, lb, step, "restore_failed")
            return                                                    # one restore per bank per poll

    # -- daily schedule (EMS in control only)
    def _active_banks(self, d):
        return [lb for lb in ("LB1", "LB2") if any(self._fb(d, lb, s) == 1 for s in ("10kw", "15kw", "25kw"))]

    def _schedule(self, plc, stop, d, raw, now_dt, now):
        today = now_dt.strftime("%Y-%m-%d")
        if self.seq is None:
            for kind, (h, m), target in (("off", self.t_off, 0), ("on", self.t_on, 1)):
                if self.st["done"].get(kind) == today:
                    continue
                age = (now_dt - now_dt.replace(hour=h, minute=m, second=0, microsecond=0)).total_seconds()
                if not 0 <= age < 120:
                    continue
                self.st["done"][kind] = today
                self._save()
                if d.get("control") != "EMS":
                    return                                            # not recorded, no retries
                bank = None
                when = "%02d:%02d" % (h, m)
                if kind == "on":
                    held = self.st.get("bank")
                    if held not in ("LB1", "LB2"):
                        self._say(now, "Schedule %s: no 10 kW step was switched off by the schedule, nothing to restore" % when,
                                  "event", "", "", "", "SKIPPED")
                        return
                    bank = held if self.st["sched"].get(held) else "skip"
                else:
                    ticked = [lb for lb in ("LB1", "LB2") if self.st["sched"].get(lb)]
                    if not ticked:
                        return                                            # no schedule box is ticked
                    pref = self.st.get("next") if self.st.get("next") in ticked else ticked[0]
                    order = [pref] + [lb for lb in ticked if lb != pref]
                    ready = [lb for lb in order if self._fb(d, lb, "10kw") == 1]
                    if not ready:
                        self._say(now, "Schedule %s: no ticked load bank has its 10 kW step on, nothing switched" % when,
                                  "event", "", "", "", "SKIPPED")
                        return
                    bank = ready[0]
                    if bank != pref:
                        self._say(now, "Schedule %s: %s has no 10 kW step on, using %s instead" % (when, pref, bank),
                                  "event", "", "", "", "OK")
                if bank == "skip":
                    if kind == "on":                                  # box unticked overnight: the step stays off, forget it
                        self._say(now, "Schedule %s: %s schedule box is not ticked, its 10 kW step stays off" % (when, self.st.get("bank")),
                                  "event", "", "", "", "SKIPPED")
                        self.st["bank"] = None
                        self._save()
                    return                                            # that bank's schedule box is not ticked
                self.seq = {"kind": kind, "bank": bank, "target": target, "when": when, "attempt": 0, "next": now, "phase": "write", "deadline": 0.0}
                break
        s = self.seq
        if s is None or now < s["next"]:
            return
        lb, tgt = s["bank"], s["target"]
        label = "%s 10 kW" % lb
        if d.get("control") != "EMS":
            self._say(now, "Schedule %s aborted: HMI took control" % s["when"], "failed", lb, "", "", "ABORTED")
            self.seq = None
            return
        if s["phase"] == "write":
            s["attempt"] += 1
            if self._cmd(raw, lb, "10kw") == tgt and self._fb(d, lb, "10kw") == tgt:
                self._finish_schedule(now, s, label, "already %s" % ("ON" if tgt else "OFF"))
                return
            ok, err = self._write(plc, stop, lb, "10kw", tgt)
            if ok:
                s["phase"], s["deadline"] = "verify", now + self.sched_verify_s
                s["next"] = now + 1
            else:
                self._schedule_failed(now, s, label, err)
            return
        if self._fb(d, lb, "10kw") == tgt:
            self._finish_schedule(now, s, label, "switched %s" % ("ON" if tgt else "OFF"))
        elif now >= s["deadline"]:
            self._schedule_failed(now, s, label, "feedback did not follow within %d s" % self.sched_verify_s)
        else:
            s["next"] = now + 1

    def _finish_schedule(self, now, s, label, what):
        if s["kind"] == "off":
            self.st["bank"] = s["bank"]
            other = "LB2" if s["bank"] == "LB1" else "LB1"
            self.st["next"] = other if self.st["sched"].get(other) else s["bank"]
        else:
            self.st["bank"] = None
        self._save()
        extra = ""
        if s["kind"] == "off":
            extra = " (back on %02d:%02d, next night %s)" % (self.t_on[0], self.t_on[1], self.st["next"])
        else:
            extra = " (tonight %s)" % self._pref_bank()
        self._say(now, "Schedule %s: %s %s%s" % (s["when"], label, what, extra), "command", s["bank"], "", str(s["target"]), "OK")
        self.seq = None

    def _pref_bank(self):
        ticked = [lb for lb in ("LB1", "LB2") if self.st["sched"].get(lb)]
        if not ticked:
            return "-"
        return self.st.get("next") if self.st.get("next") in ticked else ticked[0]

    def plan(self, now_dt):
        """(text for the page, key used to log a changed plan once). Caller holds the lock or only reads."""
        off, on = "%02d:%02d" % self.t_off, "%02d:%02d" % self.t_on
        held = self.st.get("bank")
        if held in ("LB1", "LB2"):
            return "%s 10 kW off since %s, back on %s" % (held, off, on), ("off", held)
        ticked = [lb for lb in ("LB1", "LB2") if self.st["sched"].get(lb)]
        if not ticked:
            return "Daily schedule off (no load bank ticked)", ("none",)
        pref = self._pref_bank()
        other = [lb for lb in ticked if lb != pref]
        nxt = other[0] if other else pref
        t = (now_dt.hour, now_dt.minute)
        word = "Tonight" if t < self.t_off else "Next"
        return "%s %s: %s 10 kW off \u2192 %s back on \u00b7 next night %s" % (word, off, pref, on, nxt), ("pending", pref, nxt)

    def _plan_log(self, now_dt, now):
        text, key = self.plan(now_dt)
        if key == getattr(self, "_plan_key", None):
            return
        self._plan_key = key
        if key[0] == "off":
            return                                      # the 17:05 result line already says it
        self._say(now, text, "event", "", "", "", "PLAN")


    def _schedule_failed(self, now, s, label, err):
        if s["attempt"] < 3:
            self.log.warning("Schedule %s attempt %d failed: %s", s["when"], s["attempt"], err)
            s["phase"], s["next"] = "write", now + self.retry_s
            return
        self._say(now, "Schedule %s FAILED for %s after 3 attempts: %s" % (s["when"], label, err), "failed", s["bank"], "", str(s["target"]), "FAILED")
        self.seq = None


def poll_loop(store, alerts, dash, plc_ip, slot, tag_file, dp, interval, sign_rules, log, stop, lbauto=None, dgmon=None, altmon=None):
    tags = load_tags(tag_file, log)
    tag_mtime = mtime(tag_file)
    extra = dash.tag_names()
    while not stop.is_set():
        try:
            store.set_status(False, plc_ip, "connecting")
            log.info("Connecting to PLC %s (slot %s)...", plc_ip, slot)
            with LogixDriver("%s/%s" % (plc_ip, slot)) as plc:
                if not plc.connected:
                    raise RuntimeError("could not connect")
                log.info("Connected.")
                store.set_status(True, plc_ip)
                while not stop.is_set():
                    t0 = time.time()
                    m = mtime(tag_file)
                    if m != tag_mtime:
                        tags = load_tags(tag_file, log)
                        tag_mtime = m
                        log.info("Tag file reloaded: %d tag(s).", len(tags))
                    # one read for tags.txt plus the dashboard tags that are not already in it
                    have = {t[0].lower() for t in tags}
                    plan = [(t[0], t[2], True) for t in tags] + [(n, dash.path(n), False) for n in extra if n.lower() not in have]
                    vals, raw = {}, {}
                    if plan:
                        results = plc.read(*[p[1] for p in plan])
                        if not isinstance(results, list):
                            results = [results]
                        for (name, _full, in_logger), res in zip(plan, results):
                            if res.error:
                                continue
                            for col, leaf in flatten_value(name, res.value, dp):
                                n = to_number(leaf)
                                raw[col.lower()] = n
                                if in_logger:
                                    vals[col] = n
                    lower = {k.lower(): k for k in vals}
                    if sign_rules:
                        apply_sign_rules(vals, lower)
                    t = local_clock_seconds()
                    store.add(round(t, 3), vals)
                    alerts.check(vals, lower, t)
                    d = dash.compute(raw)
                    if lbauto is not None:
                        try:
                            lbauto.tick(plc, stop, d, raw, datetime.datetime.now(), time.time())
                        except Exception as exc:  # noqa
                            log.warning("Load-bank automation error: %s", exc)
                        d["lbx"] = lbauto.view()
                    if dgmon is not None:
                        try:
                            dgmon.tick(d, time.time())
                            d["refuel"] = dgmon.view(time.time())
                        except Exception as exc:  # noqa
                            log.warning("DG monitor error: %s", exc)
                    if altmon is not None:
                        try:
                            altmon.tick(d, time.time())
                        except Exception as exc:  # noqa
                            log.warning("Alternative-data monitor error: %s", exc)
                    store.set_dash(d, raw)
                    alerts.check_dash(d, t)
                    store.set_status(True, plc_ip)
                    while store.jobs:
                        run_job(plc, store.jobs.popleft(), stop, log)
                    stop.wait(max(0.0, interval - (time.time() - t0)))
        except Exception as exc:  # noqa
            log.warning("PLC connection problem: %s", exc)
            store.set_status(False, plc_ip, str(exc)[:80])
            while store.jobs:                          # fail anything waiting
                j = store.jobs.popleft()
                j.error = "PLC not connected"
                j.done.set()
            stop.wait(5)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def handle_write(store, dash, audit, body, ip):
    """Validate a command from the page and run it on the poll thread. Returns (http code, dict)."""
    t = local_clock_seconds()
    try:
        req = json.loads(body.decode("utf-8") or "{}")
        cmd = str(req.get("cmd", ""))
    except Exception:
        return 400, {"ok": False, "error": "bad request"}
    d = store.dash or {}
    raw_old = None

    def refuse(msg, tag="", new=""):
        audit.info("%s | %s | %s | %s | -> %s | REFUSED: %s", ip, cmd, tag, "", new, msg)
        store.event(t, "Refused %s: %s (from %s)" % (cmd, msg, ip), "refused")
        return 200, {"ok": False, "error": msg}

    if cmd == "verify_failed":
        try:
            n = int(req.get("k"))
        except (TypeError, ValueError):
            return 400, {"ok": False}
        audit.info("%s | %s | K%d | | -> | NO FEEDBACK within 5 s", ip, cmd, n)
        store.event(t, "Contactor K%d did not change state within 5 s after the command" % n, "failed")
        return 200, {"ok": True}
    if cmd == "lbx":
        lb, what, val = str(req.get("lb", "")).upper(), str(req.get("what", "")), bool(req.get("value"))
        if store.lbauto is None or lb not in ("LB1", "LB2") or what not in ("auto", "sched"):
            return refuse("bad load-bank option")
        if what == "sched" and d.get("control") != "EMS":
            return refuse("the schedule can only be changed while EMS is in control")
        store.lbauto.set_flag(lb, what, val)
        names = {"auto": "auto-restore", "sched": "daily schedule"}
        audit.info("%s | lbx | %s %s | | -> %s | OK", ip, lb, names[what], "ON" if val else "OFF")
        store.event(t, "%s %s switched %s from %s" % (lb, names[what], "ON" if val else "OFF", ip), "command")
        return 200, {"ok": True}
    if cmd == "toggle":
        tid = str(req.get("id", ""))
        tag = dash.toggle_tag(tid)
        if not tag:
            return refuse("toggle tag for %s is not configured" % tid)
        cur = store.raw.get(tag.lower())
        if cur is None:
            return refuse("current value of %s is unknown" % tag, tag, "")
        want = not bool(cur)
        items, pulse = [(tag, want)], None
        m = re.match(r"^(lb[12])_", tid)
        if m:                                     # load bank: after the toggle, pulse that bank's load control signal only
            pt = split_tag(dash.c[m.group(1) + "_load_pulse"])[0]
            if pt:
                try:
                    ms = int(float(dash.c["lb_pulse_ms"]))
                except ValueError:
                    ms = 1000
                items.append((pt, True))
                pulse = (pt, ms)
        job, new, old = WriteJob(items, pulse), "1" if want else "0", str(int(cur))
        label = "%s toggled %s%s" % (tid.upper().replace("_", " "), "ON" if want else "OFF", " + load pulse" if pulse else "")
        if tid == "control":
            label = "Control switched to %s" % ("EMS" if want == (dash.c["control_flag_ems_value"].strip() == "1") else "HMI")
    elif cmd == "dg":
        dg, act = str(req.get("dg", "")).lower(), str(req.get("a", ""))
        asset = next((a for a in (d.get("assets") or []) if a["name"].lower() == dg), None)
        if asset is None or dg not in ("dg1", "dg2") or act not in ("startstop", "gb"):
            return refuse("bad DG command")
        if act == "startstop":
            state, name = asset.get("run"), None
            name = "stop" if state == 1 else "start"
        else:
            state = asset.get("gb")
            name = "gb_off" if state == 1 else "gb_on"
        if state is None:
            return refuse("%s state is unknown" % dg.upper())
        c = dash.cmds.get("%s_%s" % (dg, name))
        if not c:
            return refuse("command tag for %s %s is not configured" % (dg.upper(), name))
        tag, new, old = c["tag"], "1" if not c["inv"] else "0", None
        job = WriteJob([(tag, not c["inv"])], pulse=(tag, c["ms"]) if c["mode"] == "pulse" else None)
        label = "%s %s" % (dg.upper(), {"start": "START", "stop": "STOP", "gb_on": "GB CLOSE", "gb_off": "GB OPEN"}[name])
    elif cmd == "pvsp":
        pv = str(req.get("pv", "")).upper()
        if pv not in ("PV1", "PV2"):
            return refuse("bad PV")
        if d.get("control") != "HMI":
            return refuse("%s setpoint is locked: %s" % (pv, "EMS is in control" if d.get("control") == "EMS" else "control state is unknown"))
        try:
            v = float(req.get("value"))
        except (TypeError, ValueError):
            return refuse("setpoint is not a number", pv + "_*_Active_Power_SetpointHMI", str(req.get("value")))
        asset = next((a for a in (d.get("assets") or []) if a["name"] == pv), None) or {}
        inv, cur = asset.get("inv") or [], asset.get("sp")
        on = [i for i, x in enumerate(inv) if x == 1]
        tagall = pv + "_*_Active_Power_SetpointHMI"
        if v != v or v in (float("inf"), float("-inf")) or v < 0:
            return refuse("setpoint must be 0 or more", tagall, str(req.get("value")))
        if not on:
            return refuse("no %s inverter is on grid" % pv, tagall, "%.3g" % v)
        mx, step = dash.num("pv_inv_max_kw"), dash.num("pv_step_kw")
        if v > mx * len(on) + 1e-9:
            return refuse("%.3g kW is above %.3g kW x %d inverters on grid" % (v, mx, len(on)), tagall, "%.3g" % v)
        if cur is None:
            return refuse("current %s total setpoint is unknown, the step limit cannot be checked" % pv, tagall, "%.3g" % v)
        if abs(v - cur) > step + 1e-9:
            return refuse("step of %.3g kW is above the %.3g kW limit (current %.3g kW)" % (abs(v - cur), step, cur), tagall, "%.3g" % v)
        if abs(v - round(v)) > 1e-9:
            return refuse("enter whole kW (the setpoint tag is a DINT in kW)", tagall, "%.3g" % v)
        per = int(round(v)) // len(on)                          # whole kW, truncated (the PLC scales it internally)
        items = [(dash.pv_tag(pv, "sp", i + 1), per if i in on else 0) for i in range(len(inv))]
        job, new, old = WriteJob(items), "%d kW (%d x %d)" % (v, len(on), per), "" if cur is None else "%.3g" % cur
        tag = tagall
        label = "%s total setpoint %d kW: %d kW x %d inverters (%s)" % (pv, v, per, len(on), ", ".join("%s_%d" % (pv, i + 1) for i in on))
    elif cmd == "setpoint":
        tag = dash.c["pcs_setpoint"]
        if not tag:
            return refuse("setpoint tag is not configured")
        try:
            v = float(req.get("value"))
        except (TypeError, ValueError):
            return refuse("setpoint is not a number", tag, str(req.get("value")))
        lo, hi = dash.num("setpoint_min"), dash.num("setpoint_max")
        if v != v or v < lo or v > hi:
            return refuse("setpoint %.3g is outside %.3g to %.3g kW" % (v, lo, hi), tag, "%.3g" % v)
        job, new, old = WriteJob([(tag, v)]), "%.3g" % v, (d.get("pcs") or {}).get("setpoint")
        label = "PCS setpoint %.3g kW" % v
    elif cmd in ("pcs_start", "pcs_stop", "pcs_fault_clear"):
        c = dash.cmds.get(cmd)
        if not c:
            return refuse("command tag is not configured")
        tag, new, old = c["tag"], "1" if not c["inv"] else "0", None
        if c["mode"] == "pulse":
            job = WriteJob([(tag, not c["inv"])], pulse=(tag, c["ms"]))
        else:
            job = WriteJob([(tag, not c["inv"])])
        label = {"pcs_start": "PCS Start", "pcs_stop": "PCS Stop", "pcs_fault_clear": "PCS Fault Clear"}[cmd]
    elif cmd in ("k1", "k2", "k3", "k4"):
        n = int(cmd[1])
        c = dash.cmds.get(cmd)
        action = str(req.get("action", ""))
        if action not in ("close", "open"):
            return refuse("action must be close or open")
        if not c:
            return refuse("contactor command tag is not configured")
        if n in dash.locked:
            return refuse("contactor K%d is disabled in the configuration" % n, c["tag"], action)
        if d.get("interlock"):
            return refuse("locked: " + d["interlock"], c["tag"], action)
        want = (action == "close") != c["inv"]
        tag, new = c["tag"], "1" if want else "0"
        job, old = WriteJob([(tag, want)]), None
        label = "Contactor K%d %s (held)" % (n, action.upper())
    else:
        return refuse("unknown command")
    if store.status.get("connected") is not True:
        return refuse("PLC not connected", tag, new)
    store.jobs.append(job)
    if not job.done.wait(8):
        try:
            store.jobs.remove(job)
        except ValueError:
            pass
        return refuse("timed out waiting for the PLC", tag, new)
    if not job.ok and len(job.items) > 1:
        job.error += "; written before the failure: " + (", ".join(job.written) if job.written else "none")
    audit.info("%s | %s | %s | %s | -> %s | %s", ip, cmd, tag, "" if old is None else old, new, "OK" if job.ok else "FAILED: " + job.error)
    store.event(t, "%s sent from %s%s" % (label, ip, "" if job.ok else " - FAILED: " + job.error), "command" if job.ok else "failed")
    return 200, ({"ok": True} if job.ok else {"ok": False, "error": job.error})


LOG_EXTS = (".csv", ".tsv", ".txt")


def resolve_log_dir(cfg, cdir):
    """Folder holding the logger's CSV files: [DASH] log_dir if set, else the logger's Desktop location."""
    d = cfg.get("DASH", "log_dir", fallback="").strip() if cfg.has_section("DASH") else ""
    if d:
        return d if os.path.isabs(d) else os.path.join(cdir, d)
    user = cfg.get("LOGGING", "target_username", fallback="").strip()
    sub = cfg.get("LOGGING", "desktop_subfolder_name", fallback="PLCLogger\\csv_logs").strip()
    if user:
        return os.path.join("C:\\Users", user, "Desktop", sub.replace("\\", os.sep))
    return ""


def list_logs(log_dir):
    out = []
    try:
        for e in os.scandir(log_dir):
            if e.is_file() and e.name.lower().endswith(LOG_EXTS):
                st = e.stat()
                out.append({"name": e.name, "size": st.st_size, "mtime": int(st.st_mtime)})
    except OSError:
        return None
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def make_handler(store, html_path, dash, audit, log_dir=""):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                try:
                    with open(html_path, "rb") as f:
                        self._send(200, f.read(), "text/html; charset=utf-8")
                except OSError:
                    self._send(500, ("%s not found next to the program." % HTML_NAME).encode(), "text/plain")
            elif u.path == "/history":
                try:
                    with open(os.path.join(os.path.dirname(html_path), HISTORY_NAME), "rb") as f:
                        self._send(200, f.read(), "text/html; charset=utf-8")
                except OSError:
                    self._send(200, ("<body style='background:#0f1319;color:#d8dee6;font:14px Segoe UI'><p style='padding:30px'>%s was not found next to the program. "
                                     "Copy it into the same folder as %s." % (HISTORY_NAME, HTML_NAME)).encode(), "text/html; charset=utf-8")
            elif u.path == "/api/data":
                try:
                    since = int(parse_qs(u.query).get("since", ["0"])[0])
                except ValueError:
                    since = 0
                body = json.dumps(store.snapshot(since), allow_nan=False, separators=(",", ":")).encode()
                self._send(200, body, "application/json")
            elif u.path == "/api/logs":
                files = list_logs(log_dir) if log_dir else None
                if files is None:
                    self._send(200, json.dumps({"ok": False, "error": "Log folder not found on the server: %s" % (log_dir or "(not configured)")}).encode(), "application/json")
                else:
                    self._send(200, json.dumps({"ok": True, "dir": log_dir, "files": files}).encode(), "application/json")
            elif u.path == "/api/logs/file":
                name = parse_qs(u.query).get("name", [""])[0]
                files = list_logs(log_dir) if log_dir else None
                if not files or name not in {f["name"] for f in files}:   # only names that are in the folder listing: no path tricks
                    self._send(404, b"not found", "text/plain")
                    return
                try:
                    with open(os.path.join(log_dir, name), "rb") as f:
                        raw = f.read()
                except OSError as e:
                    self._send(500, str(e).encode(), "text/plain")
                    return
                raw = raw[:raw.rfind(b"\n") + 1] if b"\n" in raw else raw   # drop a half-written last line
                body = gzip.compress(raw, 5)
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Raw-Size", str(len(raw)))
                self.send_header("Access-Control-Expose-Headers", "X-Raw-Size")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            u = urlparse(self.path)
            if u.path != "/api/write":
                self._send(404, b"not found", "text/plain")
                return
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            body = self.rfile.read(min(n, 4096))
            code, out = handle_write(store, dash, audit, body, self.client_address[0])
            self._send(code, json.dumps(out).encode(), "application/json")
    return H


# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description="PLC live plotter")
    ap.add_argument("--config", default=None, help="Path to the logger's config.ini (default: next to this program)")
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args(argv)
    bd = base_dir()
    cfg_path = args.config or os.path.join(bd, "config.ini")
    if not os.path.isfile(cfg_path):
        sys.exit("Config file not found: %s" % cfg_path)
    cfg = configparser.ConfigParser()
    cfg.read(cfg_path)
    cdir = os.path.dirname(os.path.abspath(cfg_path))

    os.makedirs(os.path.join(cdir, "logs"), exist_ok=True)
    log = logging.getLogger("live")
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(os.path.join(cdir, "logs", "live_plotter.log"), maxBytes=1_000_000, backupCount=3)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)

    plc_ip = cfg.get("PLC", "ip_address")
    slot = cfg.getint("PLC", "processor_slot", fallback=0)
    tag_file = cfg.get("TAGS", "tag_file", fallback="tags.txt")
    if not os.path.isabs(tag_file):
        tag_file = os.path.join(cdir, tag_file)
    dp = cfg.getint("LOGGING", "decimal_places", fallback=3)
    g = lambda k, d, c=cfg.getfloat: c("LIVE", k, fallback=d)
    port = args.port or cfg.getint("LIVE", "port", fallback=8080)
    bind = cfg.get("LIVE", "bind", fallback="0.0.0.0")
    interval = g("poll_interval_seconds", cfg.getfloat("LOGGING", "poll_interval_seconds", fallback=1.0))
    history = int(g("history_seconds", 3600))
    sign = cfg.getboolean("LIVE", "apply_sign_rules", fallback=True)
    acfg = {
        "debounce": int(g("alert_debounce_samples", 1)),
        "dg1_reverse_below": g("dg1_reverse_below", 0.0),
        "freq_low": g("freq_low", 49.5), "freq_high": g("freq_high", 50.5),
        "freq_ignore_below": g("freq_ignore_below", 40.0),
    }

    dash = Dash(dict(cfg["DASH"]) if cfg.has_section("DASH") else {})
    audit = logging.getLogger("audit")
    audit.setLevel(logging.INFO)
    audit.propagate = False
    ah = RotatingFileHandler(os.path.join(cdir, "logs", "live_audit.log"), maxBytes=2_000_000, backupCount=10, encoding="utf-8")
    ah.setFormatter(logging.Formatter("%(asctime)s | %(message)s"))
    audit.addHandler(ah)

    store = Store(int(history / max(interval, 0.05)) + 20, dp)
    alerts = Alerts(store, acfg)
    stop = threading.Event()
    store.lbauto = LbAuto(dash, store, audit, os.path.join(cdir, "logs"), log)
    dgmon = DgMon(dash, store, audit, os.path.join(cdir, "logs"), log)
    altmon = AltMon(store, audit)
    th = threading.Thread(target=poll_loop, daemon=True,
                          args=(store, alerts, dash, plc_ip, slot, tag_file, dp, interval, sign, log, stop, store.lbauto, dgmon, altmon))
    th.start()

    log.info("Log folder for the History tab: %s", resolve_log_dir(cfg, cdir) or "(not configured)")
    srv = ThreadingHTTPServer((bind, port), make_handler(store, os.path.join(bd, HTML_NAME), dash, audit, resolve_log_dir(cfg, cdir)))
    log.info("Live plotter running. Open http://localhost:%d/  (PLC %s, tags: %s)", port, plc_ip, tag_file)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()


if __name__ == "__main__":
    main()
