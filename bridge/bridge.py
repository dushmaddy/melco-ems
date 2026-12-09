#!/usr/bin/env python3
"""
ESS bridge v2 - PCS, IFE breaker and energy meters (Modbus TCP) <-> Logix PLC (EtherNet/IP)

Threads
  one per Modbus device  owns its own TCP connection, polls at its own rate, executes queued writes
  PLC                    reads the command tags, publishes telemetry + bridge heartbeat/status
  main                   start / stop / fault-clear sequencer, 100 ms tick
A slow or dead device (or PLC) can never stop the PCS from being polled (PCS comm watchdog 10 s).

Register numbers in the config and in the log are 1-based, exactly as in the device manuals.

Usage
  python bridge.py -c config.yaml --check       validate config, print the complete map, exit
  python bridge.py -c config.yaml --read-only   never write to any Modbus device; sequence triggers are only logged
  python bridge.py -c config.yaml               normal operation
"""
from __future__ import annotations

import argparse
import inspect
import logging
import logging.handlers
import os
import queue
import signal
import struct
import sys
import threading
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable, Optional

import yaml
from pycomm3 import LogixDriver
from pymodbus.client import ModbusTcpClient
from pymodbus.pdu import ExceptionResponse

VERSION = "2.5"
log = logging.getLogger("bridge")

REG_TYPES = {  # Modbus data type -> (struct format, number of registers)
    "uint16": ("H", 1), "int16": ("h", 1),
    "uint32": ("I", 2), "int32": ("i", 2), "float32": ("f", 2),
}
PLC_INT_BITS = {"SINT": 8, "INT": 16, "DINT": 32}
PLC_TYPES = ("REAL", "BOOL") + tuple(PLC_INT_BITS)

# Bridge_Status bits
ST_PCS_LINK = 1 << 0    # PCS polled successfully
ST_PLC_OK = 1 << 1      # PLC link up and PLC_Heartbeat changing
ST_IFE_LINK = 1 << 2    # IFE polled successfully
ST_WRITE_ERR = 1 << 3   # a Modbus write failed in the last 10 s
ST_DEVICES_ON = 1 << 4  # Modbus devices enabled (400 V bus energised)
ST_READ_ONLY = 1 << 5   # bridge started with --read-only

# pymodbus renamed the unit-id keyword over releases: unit -> slave -> device_id
_rd = inspect.signature(ModbusTcpClient.read_holding_registers).parameters
UNIT_KW = next((k for k in ("device_id", "slave", "unit") if k in _rd), "slave")


class ModbusResponseError(Exception):
    """The device answered with a Modbus exception; the connection itself is fine."""


class Throttle:
    """Rate-limits repeated log messages per key."""

    def __init__(self):
        self._last: dict[str, float] = {}

    def ok(self, key: str, every: float) -> bool:
        now = time.monotonic()
        if now - self._last.get(key, float("-inf")) >= every:
            self._last[key] = now
            return True
        return False


class Backoff:
    def __init__(self, start: float = 1.0, cap: float = 30.0):
        self.start, self.cap = start, cap
        self.reset()

    def reset(self):
        self.delay, self.next_try = self.start, 0.0

    def ready(self) -> bool:
        return time.monotonic() >= self.next_try

    def fail(self) -> float:
        wait = self.delay
        self.next_try = time.monotonic() + wait
        self.delay = min(self.delay * 2, self.cap)
        return wait


# =========================================================================== config

@dataclass
class Point:
    """One telemetry value: Modbus register(s) -> PLC tag."""
    name: str
    device: str
    reg: int                 # 1-based register number
    plc_tag: str
    dtype: str = "uint16"
    scale: float = 1.0
    plc_type: str = "REAL"
    word_order: str = "big"  # 32-bit values: "big" = first register is the high word

    @property
    def count(self) -> int:
        return REG_TYPES[self.dtype][1]


def parse_point(d: Any, devices: dict) -> Point:
    if not isinstance(d, dict):
        raise ValueError(f"points entry is not a {{...}} mapping: {d!r}")
    unknown = set(d) - {f.name for f in fields(Point)}
    if unknown:
        raise ValueError(f"point {d.get('name')!r}: unknown keys {sorted(unknown)}")
    p = Point(**d)
    w = f"point {p.name!r}"
    if p.device not in devices:
        raise ValueError(f"{w}: device {p.device!r} is not defined under devices:")
    if not isinstance(p.reg, int) or p.reg < 1:
        raise ValueError(f"{w}: reg must be a whole number >= 1 (1-based register)")
    if p.dtype not in REG_TYPES:
        raise ValueError(f"{w}: dtype must be one of {list(REG_TYPES)}")
    if p.word_order not in ("big", "little"):
        raise ValueError(f"{w}: word_order must be big or little")
    p.plc_type = str(p.plc_type).upper()
    if p.plc_type not in PLC_TYPES:
        raise ValueError(f"{w}: plc_type must be one of {PLC_TYPES}")
    return p


@dataclass
class SeqCfg:
    """Registers and timings used by the sequences (all register numbers 1-based)."""
    fault_reg: int = 68              # FB Status Word: bit 3 = fault active
    fault_bit: int = 3
    dc_reg: int = 68                 # FB Status Word: bit 10 = DC voltage above P2.5.7.2
    dc_ready_bit: int = 10
    mcb_reg: int = 43                # Application Status Word: MCB (FC4.1)
    mcb_fb_bit: int = 10             #   feedback, 1 = closed
    mcb_ctrl_bit: int = 9            #   drive's close command
    grid_state_reg: int = 1882       # logged with status changes (0 = off)
    last_warning_reg: int = 74       # number of the last active warning, logged with status changes (0 = off)
    last_fault_reg: int = 37         # number of the last active fault, logged with status changes (0 = off)
    trip_state_reg: int = 2206       # grid code Trip State = F95 sub-code, logged with status changes and trips (0 = off)
    line_state_reg: int = 2202       # grid code Line State bits, logged with status changes (0 = off)
    gc_state_reg: int = 2203         # Grid Code State bits, logged with status changes (0 = off)
    reconnect_max_s: float = 30.0    # FC4.1 opened by the PCS while running: wait this long for auto reconnect
    control_reg: int = 1160
    run_bit: int = 0
    fault_reset_bit: int = 2
    fault_reset_pulse_s: float = 1.0
    mode_cmd_reg: int = 1531
    mode_cmd_ugrid: int = 5
    mode_cmd_afe: int = 0
    mode_fb_reg: int = 1615
    mode_fb_ugrid: int = 2
    mode_fb_afe: int = 0
    mode_timeout_s: float = 2.0
    p_setpoint_reg: int = 1533
    p_setpoint_readback: bool = False     # True: poll HR 1533 and resend if it differs from what was written
    p_setpoint_retry_s: float = 2.0       # minimum time between retries after a failed setpoint write
    p_actual_reg: int = 1508
    rampdown_timeout_s: float = 5.0
    start_delay_s: float = 10.0
    breaker_cmd_reg: int = 8000
    breaker_close: tuple = (905, 10, 4353, 1, 13107, 13107)
    breaker_open: tuple = (904, 10, 4353, 1, 13107, 13107)
    breaker_status_reg: int = 32001
    breaker_closed_value: int = 1
    breaker_open_value: int = 0
    breaker_timeout_s: float = 2.0

    @classmethod
    def from_dict(cls, d: dict) -> "SeqCfg":
        d = dict(d)
        if "status_reg" in d:
            old = d.pop("status_reg")
            log.warning("config: sequence.status_reg (%s) is obsolete since v2.3 and ignored - fault/DC are read "
                        "from fault_reg/dc_reg (HR 68), FC4.1 from mcb_reg (HR 43). Remove it from config.yaml.", old)
        unknown = set(d) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"sequence: unknown keys {sorted(unknown)}")
        c = cls(**d)
        c.breaker_close, c.breaker_open = tuple(c.breaker_close), tuple(c.breaker_open)
        return c

    def pcs_items(self):
        regs = [self.fault_reg, self.dc_reg, self.mcb_reg, self.control_reg, self.mode_fb_reg, self.p_actual_reg]
        regs += [r for r in (self.grid_state_reg, self.last_warning_reg, self.last_fault_reg,
                             self.trip_state_reg, self.line_state_reg, self.gc_state_reg) if r]
        if self.p_setpoint_readback:
            regs.append(self.p_setpoint_reg)
        return [(r, 1) for r in regs]

    def ife_items(self):
        return [(self.breaker_status_reg, 1)]


def build_blocks(items, max_regs: int, gap: int) -> list[tuple[int, int]]:
    """Merge (reg, count) items into read blocks [(start_reg, count)]."""
    merged: list[list[int]] = []
    for reg, cnt in sorted(set(items)):
        end = reg + cnt
        if merged and reg - merged[-1][1] <= gap and max(merged[-1][1], end) - merged[-1][0] <= max_regs:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([reg, end])
    return [(s, e - s) for s, e in merged]


def decode(dtype: str, word_order: str, regs: list[int]):
    fmt, n = REG_TYPES[dtype]
    words = list(regs[:n])
    if word_order == "little":
        words.reverse()
    return struct.unpack(">" + fmt, b"".join(struct.pack(">H", w) for w in words))[0]


def to_plc(p: Point, regs: list[int]):
    """Raw registers -> value for the PLC tag. No sign conversion for uint16 (raw x scale)."""
    v = decode(p.dtype, p.word_order, regs)
    if p.plc_type == "BOOL":
        return bool(v)
    if p.plc_type in PLC_INT_BITS:
        bits = PLC_INT_BITS[p.plc_type]
        iv = int(v * p.scale) & ((1 << bits) - 1)    # keep the bit pattern
        return iv - (1 << bits) if iv >= 1 << (bits - 1) else iv
    return float(v * p.scale)


# =========================================================================== Modbus device

class Job:
    """A queued write. The sequencer yields it and continues when done."""

    def __init__(self, kind: str, reg: int, values=None, bit=None, on=None, desc=""):
        self.kind, self.reg, self.values, self.bit, self.on, self.desc = kind, reg, values, bit, on, desc
        self.done = False
        self.ok = False
        self.error = ""

    def finish(self, ok: bool, error: str = ""):
        self.ok, self.error = ok, error
        self.done = True

    def poll(self, now):
        return self.done, self.ok


class ModbusDevice(threading.Thread):
    """Owns one Modbus TCP connection: polls its registers and executes writes, in its own thread."""

    def __init__(self, key: str, cfg: dict, read_items, read_only: bool):
        super().__init__(name=f"modbus-{key}", daemon=True)
        self.key = key
        self.label = cfg.get("label", key.upper())
        self.host = cfg["host"]
        self.port = cfg.get("port", 502)
        self.unit = cfg.get("unit_id", 1)
        self.poll_s = cfg.get("poll_ms", 1000) / 1000.0
        self.fast_poll_s = cfg.get("fast_poll_ms", 250) / 1000.0
        self.max_regs = max(1, int(cfg.get("max_regs_per_read", 125)))
        self.always_fc16 = cfg.get("always_fc16", False)
        self.quiet = cfg.get("quiet", False)
        self.read_only = read_only
        self.stale_s = max(3 * self.poll_s, 5.0)
        self.blocks = build_blocks(read_items, self.max_regs, cfg.get("block_gap", 0))
        self.client = ModbusTcpClient(self.host, port=self.port,
                                      timeout=cfg.get("timeout_s", 1.0), retries=cfg.get("retries", 0))
        self.jobs: queue.Queue = queue.Queue()
        self.link_ok = False
        self.last_write_error = float("-inf")
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._regs: dict[int, tuple[int, float]] = {}
        self._fast = 0
        self._last_poll = float("-inf")
        self._backoff = Backoff()
        self._thr = Throttle()
        self.enabled = threading.Event()
        self.enabled.set()
        self._disabled_logged = False

    # ---- used by other threads -------------------------------------------------
    def reg(self, reg: int, since: Optional[float] = None) -> Optional[int]:
        """Last value of a register, or None if never read / read before `since`."""
        with self._lock:
            v = self._regs.get(reg)
        if v is None or (since is not None and v[1] < since):
            return None
        return v[0]

    def regs(self, reg: int, count: int, since: Optional[float] = None) -> Optional[list[int]]:
        with self._lock:
            items = [self._regs.get(r) for r in range(reg, reg + count)]
        if any(i is None or (since is not None and i[1] < since) for i in items):
            return None
        return [i[0] for i in items]

    def write(self, reg: int, values, desc: str = "") -> Job:
        job = Job("write", reg, [int(v) & 0xFFFF for v in values], desc=desc)
        self.jobs.put(job)
        return job

    def write_bit(self, reg: int, bit: int, on: bool, desc: str = "") -> Job:
        job = Job("bit", reg, bit=bit, on=bool(on), desc=desc)
        self.jobs.put(job)
        return job

    def set_fast(self, on: bool):
        with self._lock:
            self._fast = max(0, self._fast + (1 if on else -1))
        self.jobs.put(None)   # wake the worker so the new rate applies now

    # ---- worker ------------------------------------------------------------------
    def _interval(self) -> float:
        return self.fast_poll_s if self._fast > 0 else self.poll_s

    def set_enabled(self, on: bool):
        if on:
            self.enabled.set()
        else:
            self.enabled.clear()
        self.jobs.put(None)   # wake the worker

    def run(self):
        while not self.stopping.is_set():
            if not self.enabled.is_set():
                if not self._disabled_logged:
                    self.client.close()
                    self.link_ok = False
                    self._disabled_logged = True
                    log.info("%s disconnected - devices disabled", self.label)
                self._fail_pending("devices disabled")
                self._backoff.reset()
                self.stopping.wait(0.2)
                continue
            self._disabled_logged = False
            if not self.client.connected:
                self.link_ok = False
                self._fail_pending("not connected")
                if not self._backoff.ready() or not self._connect():
                    self.stopping.wait(0.1)
                    continue
                self._last_poll = float("-inf")
            try:
                self._drain_jobs()
                if time.monotonic() >= self._last_poll + self._interval():
                    self._last_poll = time.monotonic()
                    self._poll()
                wait = max(0.0, self._last_poll + self._interval() - time.monotonic())
                try:
                    job = self.jobs.get(timeout=min(wait, 0.5))
                except queue.Empty:
                    continue
                if job is not None:
                    self._run_job(job)
            except Exception as e:
                self._drop(e)
        self.client.close()

    def _connect(self) -> bool:
        err: Any = "connect returned False"
        try:
            if self.client.connect():
                # back-off is reset only after a successful poll, not on TCP connect
                if not self.quiet or self._thr.ok("connected", 600):
                    log.info("%s %s:%d unit %d connected", self.label, self.host, self.port, self.unit)
                return True
        except Exception as e:
            err = e
        wait = self._backoff.fail()
        if self._thr.ok("connect", 600 if self.quiet else 30):
            log.warning("%s %s:%d connect failed (%s), retrying every <=%.0f s",
                        self.label, self.host, self.port, err, wait)
        return False

    def _drop(self, err):
        self.link_ok = False
        self.client.close()
        self._backoff.fail()
        if self._thr.ok("drop", 600 if self.quiet else 0):
            log.warning("%s link lost: %s", self.label, err)
        self._fail_pending(f"link lost: {err}")

    def _fail_pending(self, reason: str):
        while True:
            try:
                job = self.jobs.get_nowait()
            except queue.Empty:
                return
            if job is not None:
                self.last_write_error = time.monotonic()
                log.warning("%s write HR %d NOT sent (%s)%s", self.label, job.reg, reason,
                            f" [{job.desc}]" if job.desc else "")
                job.finish(False, reason)

    def _drain_jobs(self):
        while True:
            try:
                job = self.jobs.get_nowait()
            except queue.Empty:
                return
            if job is not None:
                self._run_job(job)

    def _call(self, fn, *args, **kw):
        kw[UNIT_KW] = self.unit
        rr = fn(*args, **kw)
        if isinstance(rr, ExceptionResponse):
            raise ModbusResponseError(str(rr))
        if rr.isError():
            raise ConnectionError(str(rr))
        return rr

    def _read_range(self, reg: int, count: int) -> list[int]:
        data: list[int] = []
        for r in range(reg, reg + count, self.max_regs):
            n = min(self.max_regs, reg + count - r)
            data.extend(self._call(self.client.read_holding_registers, r - 1, count=n).registers[:n])
        return data

    def _poll(self):
        t_start = time.monotonic()
        for start, count in self.blocks:
            try:
                data = self._read_range(start, count)
            except ModbusResponseError as e:
                if self._thr.ok(f"rd{start}", 60):
                    log.warning("%s read HR %d%s rejected: %s", self.label, start,
                                f"..{start + count - 1}" if count > 1 else "", e)
                continue
            t = time.monotonic()
            with self._lock:
                for i, v in enumerate(data):
                    self._regs[start + i] = (v, t)
            self._drain_jobs()    # service writes between reads to keep write latency low
        self.link_ok = True
        self._backoff.reset()
        took = time.monotonic() - t_start
        if took > self._interval() and self._thr.ok("slowpoll", 300):
            log.warning("%s poll pass took %.2f s (%d requests) - longer than its %.2f s interval",
                        self.label, took, sum(-(-c // self.max_regs) for _, c in self.blocks), self._interval())

    def _write_regs(self, reg: int, values: list[int]):
        if len(values) == 1 and not self.always_fc16:
            self._call(self.client.write_register, reg - 1, values[0])
        else:
            self._call(self.client.write_registers, reg - 1, values)

    def _run_job(self, job: Job):
        tag = f"  [{job.desc}]" if job.desc else ""
        if self.read_only:
            log.info("%s READ-ONLY: not writing HR %d%s", self.label, job.reg, tag)
            job.finish(False, "read-only")
            return
        try:
            if job.kind == "write":
                self._write_regs(job.reg, job.values)
                shown = job.values[0] if len(job.values) == 1 else job.values
                log.info("%s HR %d <- %s%s", self.label, job.reg, shown, tag)
            else:
                cur = self._call(self.client.read_holding_registers, job.reg - 1, count=1).registers[0]
                new = (cur | (1 << job.bit)) if job.on else (cur & ~(1 << job.bit) & 0xFFFF)
                self._write_regs(job.reg, [new])
                log.info("%s HR %d bit %d <- %d (0x%04X -> 0x%04X)%s",
                         self.label, job.reg, job.bit, int(job.on), cur, new, tag)
            job.finish(True)
        except ModbusResponseError as e:
            self.last_write_error = time.monotonic()
            log.warning("%s write HR %d REJECTED: %s%s", self.label, job.reg, e, tag)
            job.finish(False, str(e))
        except Exception as e:
            self.last_write_error = time.monotonic()
            log.warning("%s write HR %d FAILED: %s%s", self.label, job.reg, e, tag)
            job.finish(False, str(e))
            raise


# =========================================================================== PLC

class PlcWorker(threading.Thread):
    """Reads the PLC command tags and publishes telemetry, in its own thread."""

    def __init__(self, cfg: dict, points: list[Point], devices: dict, driver_factory=None):
        super().__init__(name="plc", daemon=True)
        self.path = cfg.get("path") or f"{cfg['host']}/{cfg.get('slot', 0)}"
        self.name_ = f"PLC {self.path}"
        self.timeout = cfg.get("timeout_s", 2.0)
        self.cycle_s = cfg.get("cycle_ms", 500) / 1000.0
        self.init_program_tags = cfg.get("init_program_tags", False)
        self.hb_timeout = cfg.get("heartbeat_timeout_s", 3.0)
        t = cfg["tags"]
        self.tag_start = t["start"]
        self.tag_setpoint = t["setpoint"]
        fc = t["fault_clear"]
        self.tags_fault_clear = [fc] if isinstance(fc, str) else list(fc)   # any 0->1 edge resets the fault
        if not self.tags_fault_clear:
            raise ValueError("plc.tags.fault_clear: give a tag name or a list of tag names")
        self.tag_fault_clear = self.tags_fault_clear[0]
        self.tag_plc_hb = t["plc_heartbeat"]
        self.tag_bridge_hb = t.get("bridge_heartbeat")
        self.tag_status = t.get("bridge_status")
        self.tag_bus = t.get("bus_energised")
        self.points, self.devices = points, devices
        self.driver_factory = driver_factory or LogixDriver
        self.status_word = 0      # set by main thread
        self.bridge_counter = 0   # set by main thread; published as Bridge_Heartbeat
        self.stopping = threading.Event()
        self.drv = None
        self._lock = threading.Lock()
        self._inputs: dict[str, Any] = {}
        self._hb_val: Any = None
        self._hb_changed: Optional[float] = None
        self._backoff = Backoff()
        self._thr = Throttle()

    def snapshot(self) -> tuple[bool, dict]:
        """(plc_ok, command tag values). plc_ok = link up and heartbeat changed within timeout."""
        with self._lock:
            ok = (self.drv is not None and self._hb_changed is not None
                  and time.monotonic() - self._hb_changed <= self.hb_timeout)
            return ok, dict(self._inputs)

    def run(self):
        next_t = time.monotonic()
        while not self.stopping.is_set():
            if self.drv is None:
                if not self._backoff.ready():
                    self.stopping.wait(0.1)
                    continue
                self._connect()
                if self.drv is None:
                    continue
                next_t = time.monotonic()
            try:
                self._cycle()
            except Exception as e:
                self._drop(e)
            next_t += self.cycle_s
            delay = next_t - time.monotonic()
            if delay > 0:
                self.stopping.wait(delay)
            else:
                next_t = time.monotonic()
        self._close()

    def _connect(self):
        log.info("%s connecting (uploading controller tag list)...", self.name_)
        t0 = time.monotonic()
        try:
            drv = self.driver_factory(self.path, init_program_tags=self.init_program_tags)
            drv.socket_timeout = self.timeout
            drv.open()
        except Exception as e:
            wait = self._backoff.fail()
            if self._thr.ok("connect", 30):
                log.warning("%s connect failed (%s), retrying every <=%.0f s", self.name_, e, wait)
            return
        self.drv = drv
        self._backoff.reset()
        try:
            info = drv.info
            desc = f"{info.get('product_name')}, firmware {info.get('revision')}"
        except Exception:
            desc = "?"
        log.info("%s connected in %.1f s: %s", self.name_, time.monotonic() - t0, desc)

    def _close(self):
        if self.drv is not None:
            try:
                self.drv.close()
            except Exception:
                pass
        self.drv = None

    def _drop(self, err):
        with self._lock:
            self._hb_val, self._hb_changed = None, None
        self._close()
        self._backoff.fail()
        log.warning("%s link lost: %s", self.name_, err)

    @staticmethod
    def _split(results) -> tuple[dict, list[str]]:
        if not isinstance(results, list):
            results = [results]
        ok, errs = {}, []
        for r in results:
            if r.error:
                errs.append(f"{r.tag}: {r.error}")
            else:
                ok[r.tag] = r.value
        return ok, errs

    def _cycle(self):
        inputs = [self.tag_start, self.tag_setpoint, *self.tags_fault_clear] + ([self.tag_bus] if self.tag_bus else [])
        tags = inputs + [self.tag_plc_hb]
        vals, errs = self._split(self.drv.read(*tags))
        if errs and not vals:
            raise ConnectionError("; ".join(errs))
        for e in errs:
            if self._thr.ok("r" + e.split(":")[0], 60):
                log.warning("PLC tag read failed: %s", e)
        now = time.monotonic()
        with self._lock:
            for t in inputs:                        # keep the last known value if a read fails
                if t in vals:
                    self._inputs[t] = vals[t]
            hb = vals.get(self.tag_plc_hb)
            if hb is not None and hb != self._hb_val:
                if self._hb_val is not None:        # first value is a baseline, not a change
                    self._hb_changed = now
                self._hb_val = hb

        pairs = self._telemetry()
        if self.tag_bridge_hb:
            pairs.append((self.tag_bridge_hb, self.bridge_counter % 32768))
        if self.tag_status:
            pairs.append((self.tag_status, self.status_word))
        if pairs:
            ok, errs = self._split(self.drv.write(*pairs))
            if errs and not ok:
                raise ConnectionError("; ".join(errs))
            for e in errs:
                if self._thr.ok("w" + e.split(":")[0], 60):
                    log.warning("PLC tag write failed: %s", e)

    def _telemetry(self) -> list[tuple[str, Any]]:
        pairs, now = [], time.monotonic()
        for p in self.points:
            dev = self.devices[p.device]
            if not dev.link_ok:
                continue          # keep last value in the PLC; Bridge_Status shows the link state
            regs = dev.regs(p.reg, p.count, since=now - dev.stale_s)
            if regs is not None:
                pairs.append((p.plc_tag, to_plc(p, regs)))
        return pairs


# =========================================================================== sequencer

class Delay:
    def __init__(self, seconds: float):
        self.until = time.monotonic() + seconds

    def poll(self, now):
        return now >= self.until, True


class WaitFor:
    """Waits until check(since) is True (using data read after this wait began) or the timeout."""

    def __init__(self, check: Callable[[float], bool], timeout: float):
        self.t0 = time.monotonic()
        self.deadline = self.t0 + timeout
        self.check = check

    def poll(self, now):
        if self.check(self.t0):
            return True, True
        if now >= self.deadline:
            return True, False
        return False, None


class Task:
    """Runs a generator that yields Job / Delay / WaitFor objects, one step per tick."""

    def __init__(self, name: str, gen):
        self.name, self.gen = name, gen
        self.waiting = None
        self.started = False

    def step(self, now) -> Optional[str]:
        """None while running; the generator's return value ("ok" by default) when finished."""
        val = None
        while True:
            if self.waiting is not None:
                ready, val = self.waiting.poll(now)
                if not ready:
                    return None
                self.waiting = None
            try:
                self.waiting = self.gen.send(val) if self.started else next(self.gen)
                self.started = True
            except StopIteration as e:
                return e.value if e.value is not None else "ok"

    def close(self):
        self.gen.close()


STOPPED, STARTING, RUNNING, STOPPING = "STOPPED", "STARTING", "RUNNING", "STOPPING"

# HR 2206 Trip State = F95 grid code sub-code (arfif106 manual, V1.7.7)
TRIP_STATE = {
    0: "no trip", 2: "line voltage high 1", 3: "line voltage high 2", 4: "line voltage low 1",
    5: "line voltage low 2", 6: "line frequency high 1", 7: "line frequency high 2",
    8: "line frequency low 1", 9: "line frequency low 2", 10: "LVRT three-phase", 11: "LVRT bi-phase",
    12: "separate limits / forced trip", 13: "line frequency change rate (RoCoF)",
    14: "10 min average high voltage", 16: "line voltage high 3", 17: "line voltage low 3",
    18: "line frequency high 3", 19: "line frequency low 3", 20: "anti-islanding",
    21: "bi-phase high voltage 1", 22: "bi-phase high voltage 2", 23: "bi-phase high voltage 3",
    24: "bi-phase low voltage 1", 25: "bi-phase low voltage 2", 26: "bi-phase low voltage 3",
    27: "line voltage low 4", 28: "bi-phase low voltage 4",
}


def trip_text(v) -> str:
    if v is None:
        return "?"
    return f"{v} ({TRIP_STATE.get(v, 'unknown code')})"


class Sequencer:
    def __init__(self, sc: SeqCfg, pcs: ModbusDevice, ife: ModbusDevice, plc: PlcWorker, read_only: bool):
        self.sc, self.pcs, self.ife, self.plc, self.read_only = sc, pcs, ife, plc, read_only
        self.state: Optional[str] = None      # None = unknown (no PCS data yet)
        self.task: Optional[Task] = None       # start or stop sequence
        self.aux: list[Task] = []              # fault-clear pulse
        self.pending_stop: Optional[str] = None
        self.prev_fault: Optional[bool] = None
        self.prev: dict[str, Any] = {}         # held PLC command tag values
        self.plc_was_ok = False
        self.plc_ever_ok = False
        self.devices_on = True                 # set by PowerGate
        # setpoint transmission: sp_old = value the PCS has in HR 1533 (raw int16), None = unknown
        self.sp_old: Optional[int] = None
        self.sp_old_t = 0.0
        self.sp_job: Optional[Job] = None
        self.sp_job_raw: Optional[int] = None
        self.sp_retry_at = 0.0
        self.sp_ro_logged: Optional[int] = None
        self.reconnect_since: Optional[float] = None   # FC4.1 opened by PCS while RUNNING
        self.trip_cause: Optional[int] = None          # last non-zero HR 2206 seen since the trip
        self.prev_bits: Optional[tuple] = None
        self.prev_words: Optional[tuple] = None

    # ---- helpers ---------------------------------------------------------------
    def _gc_text(self) -> str:
        """Grid code registers for the log: trip state (F95 sub-code), line state, grid code state."""
        s = self.sc
        out = ""
        if s.trip_state_reg:
            out += f", trip state (HR {s.trip_state_reg}) = {trip_text(self._pcs_fresh(s.trip_state_reg))}"
        for reg, label in ((s.line_state_reg, "line state"), (s.gc_state_reg, "grid code state")):
            if reg:
                v = self._pcs_fresh(reg)
                out += f", {label} (HR {reg}) = {'?' if v is None else f'0x{v:04X}'}"
        return out

    def _latch_trip_cause(self):
        s = self.sc
        if s.trip_state_reg:
            v = self._pcs_fresh(s.trip_state_reg)
            if v:
                self.trip_cause = v

    def _pcs_fresh(self, reg: int) -> Optional[int]:
        return self.pcs.reg(reg, since=time.monotonic() - self.pcs.stale_s)

    @staticmethod
    def _until(dev: ModbusDevice, reg: int, target: int, timeout: float) -> WaitFor:
        def check(since):
            v = dev.reg(reg, since=since)
            return v is not None and v == target
        return WaitFor(check, timeout)

    # ---- main tick -------------------------------------------------------------
    def tick(self):
        now = time.monotonic()
        s = self.sc
        if not self.devices_on:
            if self.state is not None:
                log.info("Sequencer idle - devices not powered (%s was %s)", "PCS", self.state)
                self._abandon()
            self._track_plc(act=False, idle_reason="devices not powered")
            return
        w_fault, w_dc, w_mcb = (self._pcs_fresh(r) for r in (s.fault_reg, s.dc_reg, s.mcb_reg))
        if w_fault is None or w_dc is None or w_mcb is None:
            if self.state is not None:
                log.warning("PCS data lost - %s abandoned, state unknown until PCS data returns", self.state)
                self._abandon()
            self._track_plc(act=False, idle_reason="no PCS data")
            return
        fault = bool(w_fault >> s.fault_bit & 1)
        dc_ready = bool(w_dc >> s.dc_ready_bit & 1)
        mcb_closed = bool(w_mcb >> s.mcb_fb_bit & 1)
        mcb_cmd = bool(w_mcb >> s.mcb_ctrl_bit & 1)
        self._log_status(w_fault, w_dc, w_mcb, fault, dc_ready, mcb_closed, mcb_cmd)

        if self.state is None and not self._init_state(fault):
            self._track_plc(act=False, idle_reason="PCS state not yet known")
            return

        if fault and self.prev_fault is False:
            log.warning("PCS FAULT (HR %d bit %d set), last fault (HR %d) = %s%s", s.fault_reg, s.fault_bit,
                        s.last_fault_reg, self._pcs_fresh(s.last_fault_reg) if s.last_fault_reg else "-",
                        self._gc_text())
            self._request_stop("PCS fault", abort_start=True)
        self.prev_fault = fault

        if not dc_ready and self.state in (STARTING, RUNNING):
            if self.pending_stop is None and self.state != STOPPING:
                log.warning("DC link lost%s", self._gc_text())
            self._request_stop(f"DC link lost (HR {s.dc_reg} bit {s.dc_ready_bit} = 0)", abort_start=True)

        self._supervise_mcb(now, mcb_closed, mcb_cmd, fault, dc_ready)

        self._track_plc(act=True, dc_ready=dc_ready, fault=fault)
        self._run_tasks(now)
        self._sync_setpoint(now)

    def _log_status(self, w_fault, w_dc, w_mcb, fault, dc_ready, mcb_closed, mcb_cmd):
        """Log the raw status words whenever a decision-relevant bit changes."""
        s = self.sc
        bits = (fault, dc_ready, mcb_closed, mcb_cmd, bool(w_dc >> 1 & 1), bool(w_dc >> 7 & 1))
        words = (w_fault, w_dc, w_mcb)
        if self.prev_bits is not None and bits != self.prev_bits:
            old = self.prev_words
            extra = ""
            for reg, label in ((s.grid_state_reg, "grid state"), (s.last_warning_reg, "last warning"),
                               (s.last_fault_reg, "last fault")):
                if reg:
                    v = self._pcs_fresh(reg)
                    extra += f", {label} (HR {reg}) = {'?' if v is None else v}"
            extra += self._gc_text()
            log.info("PCS status: HR %d 0x%04X->0x%04X, HR %d 0x%04X->0x%04X%s | fault %d, DC ok %d, "
                     "FC4.1 closed %d (close cmd %d), ready %d, warning %d",
                     s.dc_reg, old[1], w_dc, s.mcb_reg, old[2], w_mcb, extra,
                     *(int(b) for b in bits))
        self.prev_bits, self.prev_words = bits, words

    def _supervise_mcb(self, now, mcb_closed, mcb_cmd, fault, dc_ready):
        """FC4.1 opened by the PCS while RUNNING (e.g. grid code trip): keep the run command and 2Q1,
        give the PCS time to reconnect by itself, stop only if it does not."""
        s = self.sc
        if self.state != RUNNING:
            self.reconnect_since = None
            return
        if not mcb_closed:
            if self.reconnect_since is None:
                self.reconnect_since = now
                self.trip_cause = None
                self._latch_trip_cause()
                log.warning("PCS opened FC4.1 while running (HR %d bit %d = 0, close cmd %d, no fault, DC ok)%s - "
                            "keeping run command and 2Q1, waiting up to %.0f s for automatic reconnect",
                            s.mcb_reg, s.mcb_fb_bit, int(mcb_cmd), self._gc_text(), s.reconnect_max_s)
            else:
                self._latch_trip_cause()
                if now - self.reconnect_since >= s.reconnect_max_s:
                    self.reconnect_since = None
                    self._request_stop(f"PCS did not reconnect within {s.reconnect_max_s:.0f} s (FC4.1 still open), "
                                       f"trip cause HR {s.trip_state_reg} = {trip_text(self.trip_cause)}",
                                       abort_start=True)
        elif self.reconnect_since is not None:
            self._latch_trip_cause()
            log.info("PCS reconnected after %.1f s (FC4.1 closed again) - trip cause HR %d = %s - "
                     "resuming setpoint control", now - self.reconnect_since, s.trip_state_reg,
                     trip_text(self.trip_cause))
            self.reconnect_since = None
            self._sp_forget()          # resend the current setpoint

    def _init_state(self, fault: bool) -> bool:
        s = self.sc
        cw, mode = self._pcs_fresh(s.control_reg), self._pcs_fresh(s.mode_fb_reg)
        if cw is None or mode is None:
            return False
        running = bool(cw >> s.run_bit & 1) and mode == s.mode_fb_afe
        self.state = RUNNING if running else STOPPED
        log.info("PCS state detected: %s (HR %d = 0x%04X, HR %d = %d, fault %d)",
                 self.state, s.control_reg, cw, s.mode_fb_reg, mode, int(fault))
        self.prev_fault = fault
        self._sp_forget()
        if fault:
            self._request_stop("PCS in fault at startup/reconnect", abort_start=True)
        return True

    def _abandon(self):
        if self.task:
            self.task.close()
        for t in self.aux:
            t.close()
        self.task, self.aux = None, []
        self.state, self.pending_stop, self.prev_fault = None, None, None
        self.reconnect_since = None
        self._sp_forget()

    def _track_plc(self, act: bool, dc_ready: bool = False, fault: bool = False, idle_reason: str = ""):
        ok, inputs = self.plc.snapshot()
        if ok and not self.plc_was_ok:
            self.prev = {k: v for k, v in inputs.items() if v is not None}
            log.info("PLC OK (heartbeat alive) - command tags baselined: %s", self.prev)
        elif not ok and self.plc_was_ok:
            log.warning("PLC lost (link down or PLC_Heartbeat not changing)")
        elif ok and act:
            self._edges(inputs, dc_ready, fault)
        elif ok:
            p = self.plc
            for tag in (p.tag_start, p.tag_setpoint, *p.tags_fault_clear):
                v = inputs.get(tag)
                if v is not None and tag in self.prev and v != self.prev[tag]:
                    log.warning("%s changed to %s - IGNORED (%s)", tag, v, idle_reason)
            self.prev.update({k: v for k, v in inputs.items() if v is not None})
        self.plc_was_ok = ok
        self.plc_ever_ok = self.plc_ever_ok or ok
        if act and not ok and self.plc_ever_ok:
            if self.state == RUNNING or (self.state == STARTING and self.pending_stop is None):
                self._request_stop("PLC lost", abort_start=False)

    def _edges(self, inputs: dict, dc_ready: bool, fault: bool):
        p = self.plc
        start, prev_start = inputs.get(p.tag_start), self.prev.get(p.tag_start)
        if start is not None and prev_start is not None and bool(start) != bool(prev_start):
            log.info("%s %d -> %d", p.tag_start, int(bool(prev_start)), int(bool(start)))
            if start:
                self._request_start(dc_ready, fault)
            else:
                self._request_stop(f"{p.tag_start} 1->0", abort_start=False)

        sp = inputs.get(p.tag_setpoint)
        if sp is not None and p.tag_setpoint in self.prev and sp != self.prev[p.tag_setpoint] \
                and self.state != RUNNING:
            log.info("%s changed to %s while %s - will be sent when RUNNING", p.tag_setpoint, sp, self.state)

        for tag in p.tags_fault_clear:
            fc, prev_fc = inputs.get(tag), self.prev.get(tag)
            if fc is not None and prev_fc is not None and bool(fc) and not bool(prev_fc):
                self._request_fault_clear(fault, tag)

        self.prev.update({k: v for k, v in inputs.items() if v is not None})

    # ---- requests --------------------------------------------------------------
    def _request_start(self, dc_ready: bool, fault: bool):
        s = self.sc
        if self.state != STOPPED:
            log.warning("Start ignored - PCS is %s", self.state)
        elif not dc_ready:
            log.warning("Start ignored - DC link not ready (HR %d bit %d = 0); toggle start again",
                        s.dc_reg, s.dc_ready_bit)
        elif fault:
            log.warning("Start ignored - PCS in fault; toggle start again after fault clear")
        elif self.read_only:
            log.warning("READ-ONLY: start sequence would run now")
        else:
            self.state, self.pending_stop = STARTING, None
            self.task = Task("start", self._start_seq())
            log.info("===== START sequence =====")

    def _request_stop(self, reason: str, abort_start: bool):
        if self.state == STOPPING:
            log.info("Stop request (%s) ignored - stop sequence already running", reason)
            return
        if self.state == STARTING and not abort_start:
            if self.pending_stop is None:
                self.pending_stop = reason
                log.warning("Stop requested (%s) - will run when start sequence completes", reason)
            return
        if self.read_only:
            log.warning("READ-ONLY: stop sequence would run now (%s)", reason)
            return
        if self.state == STARTING:
            log.warning("Start sequence ABORTED: %s", reason)
            self.task.close()
        self._begin_stop(reason)

    def _begin_stop(self, reason: str):
        self.state, self.pending_stop = STOPPING, None
        self.reconnect_since = None
        self.task = Task("stop", self._stop_seq())
        log.warning("===== STOP sequence (%s) =====", reason)

    # ---- setpoint transmission ------------------------------------------------
    def _sp_forget(self):
        """The bridge no longer knows what HR 1533 holds: the next comparison sends the setpoint."""
        self.sp_old, self.sp_job, self.sp_job_raw = None, None, None

    def _sp_desired(self) -> Optional[int]:
        """Current PLC setpoint (HMI or EMS) as the integer that would be written, or None."""
        sp = self.prev.get(self.plc.tag_setpoint)
        if sp is None:
            return None
        try:
            raw = int(float(sp))                 # truncate toward zero, as agreed
        except (TypeError, ValueError):
            if self.throttle_ok("sp_nan", 60):
                log.warning("Setpoint %r is not a number - not sent", sp)
            return None
        if not -32768 <= raw <= 32767:
            if self.throttle_ok("sp_range", 60):
                log.warning("Setpoint %s out of INT range - not sent", sp)
            return None
        return raw

    def _sync_setpoint(self, now: float):
        """While RUNNING, send the PLC setpoint whenever it differs from what the PCS has (sp_old)."""
        s = self.sc
        if self.state != RUNNING:
            self.sp_job = None                   # a write still in the queue belongs to the old state
            return
        # 1) a write in progress: wait for the PCS acknowledgment
        if self.sp_job is not None:
            if not self.sp_job.done:
                return
            if self.sp_job.ok:
                self.sp_old, self.sp_old_t = self.sp_job_raw, now
            else:
                self.sp_retry_at = now + s.p_setpoint_retry_s
                log.warning("P setpoint %d not accepted (%s) - retry in %.0f s",
                            self.sp_job_raw, self.sp_job.error, s.p_setpoint_retry_s)
            self.sp_job = None
        # 2) optional read-back: the PCS changed HR 1533 by itself?
        if s.p_setpoint_readback and self.sp_old is not None:
            rb = self.pcs.reg(s.p_setpoint_reg, since=self.sp_old_t + 0.5)
            if rb is not None and rb != (self.sp_old & 0xFFFF):
                log.warning("HR %d reads %d but %d was written - sending setpoint again",
                            s.p_setpoint_reg, rb, self.sp_old & 0xFFFF)
                self.sp_old = None
        # 3) compare and send (paused while waiting for the PCS to reconnect)
        if self.reconnect_since is not None:
            return
        raw = self._sp_desired()
        if raw is None or raw == self.sp_old or now < self.sp_retry_at:
            return
        if self.read_only:
            if self.sp_ro_logged != raw:
                self.sp_ro_logged = raw
                log.info("READ-ONLY: would write HR %d <- %d", s.p_setpoint_reg, raw & 0xFFFF)
            return
        self.sp_job_raw = raw
        self.sp_job = self.pcs.write(s.p_setpoint_reg, [raw & 0xFFFF],
                                     f"P setpoint {self.prev.get(self.plc.tag_setpoint)} -> {raw}")

    def throttle_ok(self, key: str, every: float) -> bool:
        if not hasattr(self, "_thr"):
            self._thr = Throttle()
        return self._thr.ok(key, every)

    def _request_fault_clear(self, fault: bool, tag: str = ""):
        tag = tag or self.plc.tag_fault_clear
        if not fault:
            log.info("%s 0->1 ignored - no PCS fault", tag)
        elif any(t.name == "fault_clear" for t in self.aux):
            log.info("Fault clear ignored - pulse already in progress")
        elif self.read_only:
            log.warning("READ-ONLY: fault clear pulse would run now")
        else:
            log.info("Fault clear requested (%s 0->1, EMS or HMI control does not matter)", tag)
            self.aux.append(Task("fault_clear", self._fault_clear_seq()))

    # ---- task handling ---------------------------------------------------------
    def _run_tasks(self, now):
        if self.task:
            res = self.task.step(now)
            if res is not None:
                name, self.task = self.task.name, None
                if name == "start":
                    if res == "ok":
                        self.state = RUNNING
                        log.info("===== PCS RUNNING =====")
                        if self.pending_stop:
                            self._begin_stop(self.pending_stop)
                    else:
                        log.error("Start sequence FAILED: %s", res)
                        self._begin_stop(f"start failed: {res}")
                else:
                    self.state = STOPPED
                    log.info("===== PCS STOPPED =====")
        for t in list(self.aux):
            if t.step(now) is not None:
                self.aux.remove(t)

    # ---- sequences -------------------------------------------------------------
    def _start_seq(self):
        s, pcs, ife = self.sc, self.pcs, self.ife
        log.info("START 1/6: HR %d <- %d (mode uGrid), expect HR %d = %d",
                 s.mode_cmd_reg, s.mode_cmd_ugrid, s.mode_fb_reg, s.mode_fb_ugrid)
        if not (yield pcs.write(s.mode_cmd_reg, [s.mode_cmd_ugrid], "mode uGrid")):
            return f"write HR {s.mode_cmd_reg} failed"
        if not (yield self._until(pcs, s.mode_fb_reg, s.mode_fb_ugrid, s.mode_timeout_s)):
            return f"HR {s.mode_fb_reg} not {s.mode_fb_ugrid} (uGrid) within {s.mode_timeout_s} s"

        log.info("START 2/6: HR %d bit %d <- 1 (run)", s.control_reg, s.run_bit)
        if not (yield pcs.write_bit(s.control_reg, s.run_bit, True, "run")):
            return f"write HR {s.control_reg} bit {s.run_bit} failed"

        log.info("START 3/6: waiting %s s", s.start_delay_s)
        yield Delay(s.start_delay_s)

        w = self.pcs.reg(s.mcb_reg)
        log.info("START 4/6: close IFE breaker (FC4.1 %s)",
                 "unknown" if w is None else ("closed" if w >> s.mcb_fb_bit & 1 else "OPEN"))
        ife.set_fast(True)
        try:
            if not (yield ife.write(s.breaker_cmd_reg, s.breaker_close, "close breaker")):
                return "IFE close command failed"
            log.info("START 5/6: waiting up to %s s for HR %d = %d (breaker closed)",
                     s.breaker_timeout_s, s.breaker_status_reg, s.breaker_closed_value)
            if not (yield self._until(ife, s.breaker_status_reg, s.breaker_closed_value, s.breaker_timeout_s)):
                return f"breaker not closed within {s.breaker_timeout_s} s"
        finally:
            ife.set_fast(False)

        log.info("START 6/6: HR %d <- %d (mode AFE), expect HR %d = %d",
                 s.mode_cmd_reg, s.mode_cmd_afe, s.mode_fb_reg, s.mode_fb_afe)
        if not (yield pcs.write(s.mode_cmd_reg, [s.mode_cmd_afe], "mode AFE")):
            return f"write HR {s.mode_cmd_reg} failed"
        if not (yield self._until(pcs, s.mode_fb_reg, s.mode_fb_afe, s.mode_timeout_s)):
            return f"HR {s.mode_fb_reg} not {s.mode_fb_afe} (AFE) within {s.mode_timeout_s} s"
        return "ok"

    def _stop_seq(self):
        s, pcs, ife = self.sc, self.pcs, self.ife
        log.info("STOP 1/4: HR %d <- 0 (P setpoint), wait up to %s s for HR %d = 0",
                 s.p_setpoint_reg, s.rampdown_timeout_s, s.p_actual_reg)
        if (yield pcs.write(s.p_setpoint_reg, [0], "P setpoint 0")):
            self.sp_old, self.sp_old_t = 0, time.monotonic()   # PCS now holds 0
        else:
            self.sp_old = None                                 # unknown -> resent on next RUNNING
        if not (yield self._until(pcs, s.p_actual_reg, 0, s.rampdown_timeout_s)):
            log.warning("STOP 1/4: HR %d not 0 after %s s - continuing", s.p_actual_reg, s.rampdown_timeout_s)

        log.info("STOP 2/4: HR %d bit %d <- 0 (stop)", s.control_reg, s.run_bit)
        yield pcs.write_bit(s.control_reg, s.run_bit, False, "stop")

        log.info("STOP 3/4: open IFE breaker, wait up to %s s for HR %d = %d",
                 s.breaker_timeout_s, s.breaker_status_reg, s.breaker_open_value)
        ife.set_fast(True)
        try:
            yield ife.write(s.breaker_cmd_reg, s.breaker_open, "open breaker")
            if not (yield self._until(ife, s.breaker_status_reg, s.breaker_open_value, s.breaker_timeout_s)):
                log.warning("STOP 3/4: breaker not confirmed open after %s s - continuing", s.breaker_timeout_s)
        finally:
            ife.set_fast(False)

        log.info("STOP 4/4: HR %d <- %d (mode uGrid)", s.mode_cmd_reg, s.mode_cmd_ugrid)
        yield pcs.write(s.mode_cmd_reg, [s.mode_cmd_ugrid], "mode uGrid")
        if not (yield self._until(pcs, s.mode_fb_reg, s.mode_fb_ugrid, s.mode_timeout_s)):
            log.warning("STOP 4/4: HR %d not %d (uGrid) within %s s", s.mode_fb_reg, s.mode_fb_ugrid,
                        s.mode_timeout_s)
        return "ok"

    def _fault_clear_seq(self):
        s = self.sc
        yield self.pcs.write_bit(s.control_reg, s.fault_reset_bit, True, "fault reset")
        yield Delay(s.fault_reset_pulse_s)
        yield self.pcs.write_bit(s.control_reg, s.fault_reset_bit, False, "fault reset end")


# =========================================================================== power gate

class PowerGate:
    """Enables Modbus polling only while the PLC reports the 400 V bus energised (BOOL tag).

    * The tag must stay FALSE for `off_debounce_s` before anything is disconnected, so a short
      flicker of ESS_Bus_Voltage during a bus disturbance changes nothing.
    * While the PCS is not STOPPED (starting, running or stopping) the PCS link is kept, so the
      PCS comm watchdog (fieldbus fault F67) cannot trip and the stop sequence can still run.
      The PCS is disconnected once it is STOPPED (or its state is unknown) and the bus is still off.
    * At startup the devices are enabled until the tag has been read, so a bridge restart
      while the PCS is running does not leave the PCS unpolled."""

    def __init__(self, cfg: dict, plc: PlcWorker, devices: dict, seq: Sequencer, points: list[Point]):
        self.plc, self.devices, self.seq = plc, devices, seq
        self.delay = cfg.get("connect_delay_s", 5.0)
        self.off_debounce = cfg.get("off_debounce_s", 3.0)
        self.keep_pcs = cfg.get("keep_pcs_while_running", True)
        self.bus: Optional[bool] = None          # debounced state
        self.raw: Optional[bool] = None          # last tag value
        self.raw_off_at: Optional[float] = None
        self.bus_on_at: Optional[float] = None
        self.enabled = True                      # all devices enabled
        self.pcs_held = False                    # bus off, but PCS kept connected
        jp = cfg.get("jp_ess_point")
        self.jp_point = next((p for p in points if p.name == jp), None) if jp else None
        if jp and self.jp_point is None:
            raise ValueError(f"power: jp_ess_point {jp!r} is not a point name")
        self.jp_on = cfg.get("jp_ess_on_above", 200.0)
        self.jp_off = cfg.get("jp_ess_off_at_or_below", 0.0)
        self.jp_state: Optional[bool] = None

    def _pcs_active(self) -> bool:
        return self.seq.state in (STARTING, RUNNING, STOPPING)

    def _set(self, on: bool, keep_pcs: bool = False):
        self.enabled = on
        for name, d in self.devices.items():
            d.set_enabled(on or (keep_pcs and name == "pcs"))
        self.pcs_held = (not on) and keep_pcs
        self.seq.devices_on = on or keep_pcs

    def update(self):
        now = time.monotonic()
        tag = self.plc.tag_bus
        if tag:
            v = self.plc.snapshot()[1].get(tag)       # last known value (kept if the PLC is lost)
            if v is not None and bool(v) != self.raw:
                self.raw = bool(v)
                if self.raw:
                    if self.bus is False:
                        log.info("400V Bus energised")
                        self.bus, self.bus_on_at = True, now
                        if not self.enabled:
                            log.info("Connecting to devices in %.0f s", self.delay)
                    elif self.raw_off_at is not None:
                        log.info("400V Bus signal back after %.1f s - ignored (debounce %.1f s)",
                                 now - self.raw_off_at, self.off_debounce)
                    else:
                        self.bus = True
                    self.raw_off_at = None
                else:
                    self.raw_off_at = now
                    if self.bus is not False and self.off_debounce > 0:
                        log.info("400V Bus signal FALSE - waiting %.1f s before disconnecting", self.off_debounce)
            # debounced OFF
            if self.raw is False and self.bus is not False and now - (self.raw_off_at or now) >= self.off_debounce:
                self.bus = False
                keep = self.keep_pcs and self._pcs_active()
                log.warning("400V Bus deenergised for %.1f s - Modbus devices disabled%s", now - self.raw_off_at,
                            f" (PCS kept connected while {self.seq.state})" if keep else "")
                self._set(False, keep_pcs=keep)
            # PCS held while the bus is off: release it once the PCS is stopped
            if self.pcs_held and self.bus is False and not self._pcs_active():
                log.info("PCS %s - disconnecting PCS too (bus still off)", self.seq.state or "state unknown")
                self._set(False, keep_pcs=False)
            # bus back: enable everything after the connect delay
            if self.bus and not self.enabled and now - self.bus_on_at >= self.delay:
                log.info("Devices enabled - connecting")
                self._set(True)
        self._jp_ess()

    def _jp_ess(self):
        """Log-only: JP ESS energised / off from the EM1 line voltage."""
        p = self.jp_point
        if p is None or not self.enabled:
            return
        dev = self.devices[p.device]
        regs = dev.regs(p.reg, p.count, since=time.monotonic() - dev.stale_s)
        if regs is None:
            return
        v = decode(p.dtype, p.word_order, regs) * p.scale
        if v > self.jp_on and self.jp_state is not True:
            self.jp_state = True
            log.info("JP ESS Energised (%.1f V)", v)
        elif v <= self.jp_off and self.jp_state is not False:
            self.jp_state = False
            log.info("JP ESS Off (%.1f V)", v)


# =========================================================================== bridge

class Bridge:
    def __init__(self, cfg: dict, read_only: bool = False, driver_factory=None):
        self.read_only = read_only
        self.sc = SeqCfg.from_dict(cfg.get("sequence") or {})
        dev_cfg = cfg["devices"]
        for req in ("pcs", "ife"):
            if req not in dev_cfg:
                raise ValueError(f"devices: '{req}' is required")
        self.points = [parse_point(d, dev_cfg) for d in cfg.get("points") or []]
        names = [p.name for p in self.points]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate point names: {dupes}")
        items: dict[str, list] = {k: [] for k in dev_cfg}
        for p in self.points:
            items[p.device].append((p.reg, p.count))
        items["pcs"] += self.sc.pcs_items()
        items["ife"] += self.sc.ife_items()
        self.devices = {k: ModbusDevice(k, c, items[k], read_only) for k, c in dev_cfg.items()}
        self.plc = PlcWorker(cfg["plc"], self.points, self.devices, driver_factory)
        self.seq = Sequencer(self.sc, self.devices["pcs"], self.devices["ife"], self.plc, read_only)
        self.gate = PowerGate(cfg.get("power") or {}, self.plc, self.devices, self.seq, self.points)
        self.tick_s = 0.1

    def _status(self) -> int:
        now, st = time.monotonic(), 0
        if self.devices["pcs"].link_ok:
            st |= ST_PCS_LINK
        if self.plc.snapshot()[0]:
            st |= ST_PLC_OK
        if self.devices["ife"].link_ok:
            st |= ST_IFE_LINK
        if any(now - d.last_write_error < 10 for d in self.devices.values()):
            st |= ST_WRITE_ERR
        if self.gate.enabled:
            st |= ST_DEVICES_ON
        if self.read_only:
            st |= ST_READ_ONLY
        return st

    def run(self, stop: threading.Event):
        log.info("Bridge running%s", " - READ-ONLY (no Modbus writes)" if self.read_only else "")
        for d in self.devices.values():
            d.start()
        self.plc.start()
        counter = 0
        try:
            while not stop.is_set():
                try:
                    self.gate.update()
                    self.seq.tick()
                except Exception:
                    log.exception("unexpected error in sequencer")
                counter += 1
                self.plc.bridge_counter = counter
                self.plc.status_word = self._status()
                stop.wait(self.tick_s)
        finally:
            self.shutdown()

    def shutdown(self):
        log.info("Bridge stopping - no writes on exit (PCS comm watchdog will trip after 10 s)")
        workers = list(self.devices.values()) + [self.plc]
        for w in workers:
            w.stopping.set()
        deadline = time.monotonic() + 5
        for w in workers:
            w.join(timeout=max(0.0, deadline - time.monotonic()))
        stuck = [w.name for w in workers if w.is_alive()]
        if stuck:
            log.warning("Threads still busy at exit (abandoned): %s", ", ".join(stuck))
        log.info("Bridge stopped")

    def print_check(self):
        print(f"ESS bridge v{VERSION} - config OK\n\nDevices:")
        for d in self.devices.values():
            regs = ", ".join(f"{s}" if c == 1 else f"{s}-{s + c - 1}" for s, c in d.blocks)
            print(f"  {d.label:6s} {d.host}:{d.port} unit {d.unit}, poll {d.poll_s * 1000:.0f} ms, "
                  f"{len(d.blocks)} read block(s): HR {regs}")
        print(f"\nPLC {self.plc.path}, cycle {self.plc.cycle_s * 1000:.0f} ms, heartbeat "
              f"{self.plc.tag_plc_hb} (timeout {self.plc.hb_timeout} s)")
        print(f"  inputs : {self.plc.tag_start}, {self.plc.tag_setpoint}, fault clear: {', '.join(self.plc.tags_fault_clear)}")
        print(f"  outputs: {self.plc.tag_bridge_hb}, {self.plc.tag_status}")
        if self.plc.tag_bus:
            print(f"  power  : {self.plc.tag_bus} (BOOL) gates all Modbus devices: off after {self.gate.off_debounce} s FALSE, "
                  f"on {self.gate.delay} s after TRUE, PCS kept while not stopped: {self.gate.keep_pcs}")
        else:
            print("  power  : no bus tag configured - Modbus devices always enabled")
        print(f"\nTelemetry ({len(self.points)} points):")
        for p in self.points:
            print(f"  {self.devices[p.device].label:6s} HR {p.reg:<6d} {p.dtype:8s} x{p.scale:<6g} -> "
                  f"{p.plc_tag} ({p.plc_type})")
        s = self.sc
        print("\nSequence:")
        print(f"  PCS fault HR {s.fault_reg} bit {s.fault_bit}, DC ready HR {s.dc_reg} bit {s.dc_ready_bit}")
        print(f"  FC4.1 (MCB) HR {s.mcb_reg}: feedback bit {s.mcb_fb_bit}, close cmd bit {s.mcb_ctrl_bit}; "
              f"opened while running -> wait up to {s.reconnect_max_s:g} s for auto reconnect")
        diag = [f"{n} HR {r}" for r, n in ((s.grid_state_reg, "grid state"), (s.last_warning_reg, "last warning"),
                                            (s.last_fault_reg, "last fault")) if r]
        if diag:
            print("  logged with every status change: " + ", ".join(diag))
        print(f"  control HR {s.control_reg}: run bit {s.run_bit}, fault reset bit {s.fault_reset_bit} "
              f"({s.fault_reset_pulse_s} s pulse)")
        print(f"  mode cmd HR {s.mode_cmd_reg} (uGrid {s.mode_cmd_ugrid}, AFE {s.mode_cmd_afe}), "
              f"feedback HR {s.mode_fb_reg} (uGrid {s.mode_fb_ugrid}, AFE {s.mode_fb_afe}), "
              f"timeout {s.mode_timeout_s} s")
        print(f"  P setpoint HR {s.p_setpoint_reg} (sent while RUNNING when it differs from the last "
              f"acknowledged value; read-back {'ON' if s.p_setpoint_readback else 'off'})")
        print(f"  P actual HR {s.p_actual_reg}, "
              f"ramp-down timeout {s.rampdown_timeout_s} s, start delay {s.start_delay_s} s")
        print(f"  breaker cmd HR {s.breaker_cmd_reg}: close {list(s.breaker_close)}, open {list(s.breaker_open)}")
        print(f"  breaker status HR {s.breaker_status_reg} (closed {s.breaker_closed_value}, "
              f"open {s.breaker_open_value}), timeout {s.breaker_timeout_s} s")


def setup_logging(cfg: dict, level_override: Optional[str]):
    lc = cfg.get("logging") or {}
    level = (level_override or lc.get("level", "INFO")).upper()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    if lc.get("file"):
        path = Path(lc["file"])
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=int(lc.get("max_mb", 10)) * 1_000_000,
                                                  backupCount=lc.get("backups", 5), encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)   # link errors are logged by the bridge
    logging.getLogger("pycomm3").setLevel(logging.CRITICAL)


def main():
    ap = argparse.ArgumentParser(description="ESS bridge: Modbus TCP devices <-> Logix PLC")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--check", action="store_true", help="validate config, print the map, exit")
    ap.add_argument("--read-only", action="store_true", help="never write to any Modbus device")
    ap.add_argument("--log-level", help="override logging level (DEBUG, INFO, ...)")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.is_absolute() and not cfg_path.exists():
        # fall back to the folder of the exe (PyInstaller) or of bridge.py
        app_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
        cfg_path = app_dir / cfg_path
    cfg_path = cfg_path.resolve()
    os.chdir(cfg_path.parent)          # relative paths in the config (logs/...) are next to the config
    with open(cfg_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    setup_logging(cfg, args.log_level)
    log.info("ESS bridge v%s, config %s", VERSION, cfg_path)

    try:
        bridge = Bridge(cfg, read_only=args.read_only)
    except (KeyError, ValueError, TypeError, AttributeError) as e:
        log.error("config error: %s", e)
        sys.exit(2)

    if args.check:
        bridge.print_check()
        return

    stop = threading.Event()

    def on_signal(*_):
        if stop.is_set():                      # second Ctrl+C: exit now
            log.warning("Forced exit")
            os._exit(1)
        log.info("Stop requested (Ctrl+C again to force)")
        stop.set()
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_signal)
    bridge.run(stop)


if __name__ == "__main__":
    main()