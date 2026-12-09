"""
agc_reader.py - backup source for DG2 power (EMS input register 59).

Reads DG2 active power straight from the AGC-4 (172.16.66.153) with Modbus
function code 4 (input register 520) and writes it to the ControlLogix:
    ALT_DG2_Power   REAL  DG2 active power, kW
    ALT_DG2_Counter DINT  +1 after every SUCCESSFUL read (freshness signal)
The counter only moves when a fresh value was read, so the PLC can tell a live
backup from a dead one even when the power value itself is steady.

Independent of the ESS bridge: it never talks to the PCS.

v2 (1 Dec 2026): adds a D-70 probe in its own thread (never delays the DG2 reads).
Every PROBE_EVERY_S it opens a NEW connection to the cluster 2 D-70 (66.152),
reads the same 88 holding registers the Micro820 reads for CBB_1 (unit 4) and
CBB_5 (unit 8), closes the connection, and logs every change of state:
    D70 unit N FRESH      values changing
    D70 unit N STALE      D-70 answers, but the values have not changed for PROBE_STALE_S
    D70 unit N NO_CONNECT new TCP connection refused / timed out
    D70 unit N NO_REPLY   connected, but no / bad Modbus reply
Nothing is written to the PLC by the probe.

Usage:
    agc_reader.exe              run (as a service via NSSM)
    agc_reader.exe --dry-run    read the AGC and print, do not write to the PLC
"""
import argparse
import logging
import logging.handlers
import os
import socket
import struct
import sys
import threading
import time

# ----------------------------- settings -----------------------------
AGC_HOST = "172.16.66.153"
AGC_PORT = 502
AGC_UNIT = 1
AGC_REG = 520            # 1-based input register (function code 4), as in Modbus Poll
AGC_SCALE = 1.0          # GenSet2_Sig[18] scaling = 1
AGC_TIMEOUT_S = 1.0

PLC_PATH = "172.16.27.151/2"   # ControlLogix IP / slot (same as the bridge)
TAG_POWER = "ALT_DG2_Power"
TAG_COUNTER = "ALT_DG2_Counter"

# D-70 probe (cluster 2 gateway, same request as the Micro820 DIRIS_D70 blocks)
PROBE_ENABLED = True
D70_HOST = "172.16.66.152"
D70_PORT = 502
D70_UNITS = {4: "CBB_1", 8: "CBB_5"}   # UnitId 3 = CLXTag1 = CBB_0, so unit = CBB index + 3
D70_REG = 18437          # 1-based holding register (function code 3) = MBAddress 18436 + 1
D70_COUNT = 88
PROBE_EVERY_S = 5.0
PROBE_STALE_S = 30.0     # unchanged this long = STALE (DG2 feeder values normally change every second)
PROBE_TIMEOUT_S = 2.0

POLL_S = 0.5
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "logs", "agc_reader.log")
QUIET_S = 600            # repeat the same error at most every 10 min
# ---------------------------------------------------------------------

log = logging.getLogger("agc_reader")


class ModbusFC4:
    """Minimal Modbus TCP client, function 4 only, one persistent connection."""

    def __init__(self, host, port, unit, timeout):
        self.host, self.port, self.unit, self.timeout = host, port, unit, timeout
        self.sock = None
        self.tid = 0

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("connection closed by device")
            buf += chunk
        return buf

    def read_input(self, reg_1based, count=1):
        if self.sock is None:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.sock.settimeout(self.timeout)
        self.tid = (self.tid + 1) % 65536
        pdu = struct.pack(">BHH", 4, reg_1based - 1, count)
        self.sock.sendall(struct.pack(">HHHB", self.tid, 0, len(pdu) + 1, self.unit) + pdu)
        tid, _, length, _ = struct.unpack(">HHHB", self._recv(7))
        body = self._recv(length - 1)
        if tid != self.tid:
            raise ConnectionError(f"transaction id mismatch ({tid} != {self.tid})")
        if body[0] & 0x80:
            raise ValueError(f"Modbus exception {body[1]}")
        n = body[1]
        return list(struct.unpack(">" + "h" * (n // 2), body[2:2 + n]))  # signed 16-bit


class ProbeConnectError(Exception):
    pass


class ProbeReplyError(Exception):
    pass


def modbus_read_once(host, port, unit, fc, reg_1based, count, timeout):
    """Open a NEW connection, read once, close.
    Raises ProbeConnectError if the TCP connection can't be opened,
    ProbeReplyError if connected but the Modbus reply is missing or bad."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except Exception as e:  # noqa: BLE001
        raise ProbeConnectError(f"{type(e).__name__}: {e}") from e
    try:
        sock.settimeout(timeout)
        pdu = struct.pack(">BHH", fc, reg_1based - 1, count)
        sock.sendall(struct.pack(">HHHB", 1, 0, len(pdu) + 1, unit) + pdu)

        def recv(n):
            buf = b""
            while len(buf) < n:
                chunk = sock.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError("connection closed by device")
                buf += chunk
            return buf

        try:
            _, _, length, _ = struct.unpack(">HHHB", recv(7))
            body = recv(length - 1)
        except Exception as e:  # noqa: BLE001
            raise ProbeReplyError(f"{type(e).__name__}: {e}") from e
        if body[0] & 0x80:
            raise ProbeReplyError(f"Modbus exception {body[1]}")
        return body[2:2 + body[1]]
    finally:
        try:
            sock.close()
        except OSError:
            pass


def d70_probe_loop():
    """Runs in its own thread. Logs only changes of state per unit."""
    state = {u: None for u in D70_UNITS}
    last_vals = {u: None for u in D70_UNITS}
    last_change = {u: time.monotonic() for u in D70_UNITS}
    since = {u: time.time() for u in D70_UNITS}
    log.info("D70 probe started: %s units %s, every %.0f s, stale after %.0f s",
             D70_HOST, list(D70_UNITS), PROBE_EVERY_S, PROBE_STALE_S)
    while True:
        t0 = time.monotonic()
        for unit, name in D70_UNITS.items():
            detail = ""
            try:
                vals = modbus_read_once(D70_HOST, D70_PORT, unit, 3, D70_REG, D70_COUNT, PROBE_TIMEOUT_S)
                now = time.monotonic()
                if vals != last_vals[unit]:
                    last_vals[unit] = vals
                    last_change[unit] = now
                new = "STALE" if now - last_change[unit] >= PROBE_STALE_S else "FRESH"
            except ProbeConnectError as e:
                new, detail = "NO_CONNECT", str(e)
            except Exception as e:  # noqa: BLE001  (ProbeReplyError and anything unexpected)
                new, detail = "NO_REPLY", str(e)
            if new != state[unit]:
                if state[unit] is not None:
                    dur = int(time.time() - since[unit])
                    log.info("D70 unit %d %s: %s -> %s (previous state lasted %d s) %s",
                             unit, name, state[unit], new, dur, detail)
                else:
                    log.info("D70 unit %d %s: %s %s", unit, name, new, detail)
                state[unit] = new
                since[unit] = time.time()
        time.sleep(max(0.0, PROBE_EVERY_S - (time.monotonic() - t0)))


class Throttle:
    """Log an error once, then again only if it changes or QUIET_S has passed."""

    def __init__(self):
        self.last = {}

    def error(self, key, msg):
        now = time.time()
        prev = self.last.get(key)
        if prev is None or prev[0] != msg or now - prev[1] >= QUIET_S:
            log.warning(msg)
            self.last[key] = (msg, now)

    def clear(self, key, msg):
        if key in self.last:
            log.info(msg)
            del self.last[key]


def setup_logging():
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)
    log.setLevel(logging.INFO)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="read and print only, no PLC writes")
    args = ap.parse_args()
    setup_logging()
    log.info("agc_reader started: %s:%d unit %d input reg %d -> %s / %s on %s%s",
             AGC_HOST, AGC_PORT, AGC_UNIT, AGC_REG, TAG_POWER, TAG_COUNTER, PLC_PATH,
             " (DRY RUN)" if args.dry_run else "")

    if PROBE_ENABLED:
        threading.Thread(target=d70_probe_loop, name="d70_probe", daemon=True).start()

    agc = ModbusFC4(AGC_HOST, AGC_PORT, AGC_UNIT, AGC_TIMEOUT_S)
    plc = None
    counter = 0
    thr = Throttle()

    while True:
        t0 = time.monotonic()

        # 1. read the AGC
        value = None
        try:
            value = agc.read_input(AGC_REG, 1)[0] * AGC_SCALE
            thr.clear("agc", "AGC read OK again")
        except Exception as e:  # noqa: BLE001
            agc.close()
            thr.error("agc", f"AGC read failed: {e}")

        # 2. write to the PLC (only after a successful read)
        if value is not None:
            counter = (counter + 1) % 1_000_000
            if args.dry_run:
                print(f"{time.strftime('%H:%M:%S')}  DG2 power = {value:g} kW  counter = {counter}")
            else:
                try:
                    if plc is None:
                        from pycomm3 import LogixDriver
                        plc = LogixDriver(PLC_PATH, init_program_tags=False)
                        plc.open()
                    res = plc.write((TAG_POWER, float(value)), (TAG_COUNTER, counter))
                    bad = [r for r in res if r.error]
                    if bad:
                        raise RuntimeError("; ".join(f"{r.tag}: {r.error}" for r in bad))
                    thr.clear("plc", "PLC write OK again")
                except Exception as e:  # noqa: BLE001
                    thr.error("plc", f"PLC write failed: {e}")
                    try:
                        if plc:
                            plc.close()
                    except Exception:  # noqa: BLE001
                        pass
                    plc = None

        time.sleep(max(0.0, POLL_S - (time.monotonic() - t0)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("stopped")
