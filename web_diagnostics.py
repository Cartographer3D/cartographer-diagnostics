#!/usr/bin/env python3
"""Cartographer Diagnostics - live view of the probe's sample stream.

    python3 web_diagnostics.py                  # then open http://<printer-ip>:4002
    python3 web_diagnostics.py --install-extra  # add the full-rate stream to Klipper

Standard library only, so it runs with the system python3 on any Klipper host.

The page plots the probe's frequency readings as they arrive, runs a health
check that looks for probe faults (see analysis.py), and can run the
touch test (the TAP_DATA macro from tools.cartographer3d.com/touchtest) while
you watch. Samples come from Klipper's API socket:

  * with klipper/cartographer_live.py installed, every sample (several hundred a second);
  * without it, only the latest reading, about four times a second.

The page can move the printer and restart Klipper, so by default it only answers
clients on the local network (see --public / --allow-host).
"""

import argparse
import glob
import io
import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import analysis  # noqa: E402  (lives beside this script)

BASEDIR = os.path.expanduser("~")
try:
    with open("/etc/os-release") as _f:
        if "ID=buildroot" in _f.read():
            BASEDIR = "/usr/data"
except OSError:
    pass

KLIPPER_DIR = os.path.join(BASEDIR, "klipper")
EXTRA_NAME = "cartographer_live.py"
EXTRA_SRC = os.path.join(SCRIPT_DIR, "klipper", EXTRA_NAME)
EXTRA_DST = os.path.join(KLIPPER_DIR, "klippy", "extras", EXTRA_NAME)
EXTRA_SECTION = "[cartographer_live]"
PAGE = os.path.join(SCRIPT_DIR, "web", "index.html")
RESOURCES = os.path.join(SCRIPT_DIR, "resources")

UDS_PATHS = [os.path.join(BASEDIR, "printer_data", "comms", "klippy.sock"), "/tmp/klippy_uds"]
MOONRAKER_BASES = ["http://127.0.0.1:7125", "http://localhost:7125", "http://127.0.0.1", "http://localhost"]
_moon_base = None
_uds_override = None

# The two descents of the TAP_DATA macro: (label, CSV name used by the online tool, feedrate).
# Each test adds a random id to the names (tapdata2mms-1a2b3c4d.csv) so uploads never collide.
TOUCH_RUNS = [("2 mm/s", "tapdata2mms.csv", 120), ("3.3 mm/s", "tapdata3mms.csv", 200)]
TOUCH_START_Z = 5.0
TOUCH_END_Z = -0.5
HEALTH_SECONDS = 10
HEALTH_CHOICES = (10, 300)       # quick and extended health checks
TOOL_VERSION = "1.0.0"

CSV_HEADER = "time,frequency,temperature,position_x,position_y,position_z"
# Config sections and log lines worth having when someone else analyses a dump
DUMP_SECTIONS = re.compile(r"^(mcu )?(cartographer|scanner)\b|^(stepper_z\d*|bed_mesh|safe_z_home|temperature_sensor cartographer)$")
# Print start macros, whatever the spelling: PRINT_START, START_PRINT, _PRINT_START_BASE ...
DUMP_MACROS = re.compile(r"^gcode_macro\s+\w*(print_start|start_print)\w*$", re.I)
DUMP_LOG_LINES = re.compile(r"cartograph|scanner|retransmit|timer too close|shutdown|lost communication|"
                            r"timeout|error|canbus|mcu '", re.I)
DUMP_LOG_TAIL = 2 * 1024 * 1024
DUMP_LOG_MAX = 1500

# Results kept in memory for the data dump: the last few health checks and the last touch test
_results = {"health": [], "touch": None}


class DiagError(Exception):
    pass


# --------------------------------------------------------------------------------------
# Moonraker
# --------------------------------------------------------------------------------------

def moonraker(path, method="GET", timeout=8):
    """Call Moonraker. Returns (result, error): result is None when the call failed."""
    global _moon_base
    error = "Moonraker is not reachable."
    for base in ([_moon_base] if _moon_base else MOONRAKER_BASES):
        try:
            req = urllib.request.Request(base + path, method=method, data=b"" if method == "POST" else None)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(data, dict) and "result" in data:
                _moon_base = base
                return data["result"], None
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8", "replace"))["error"]["message"]
            except (ValueError, KeyError, TypeError):
                msg = "HTTP %d" % e.code
            if base == _moon_base or e.code != 404:
                _moon_base = base
                return None, str(msg)
        except (OSError, ValueError) as e:
            error = "Moonraker did not answer (%s)." % e
    _moon_base = None
    return None, error


def gcode(script, timeout=300):
    _, err = moonraker("/printer/gcode/script?script=" + urllib.parse.quote(script), "POST", timeout)
    if err:
        raise DiagError(err)


def printer_objects(query):
    res, _ = moonraker("/printer/objects/query?" + query)
    return (res or {}).get("status") or {}


def printer_info():
    info, err = moonraker("/printer/info")
    st = printer_objects("print_stats&toolhead&cartographer")
    state = (st.get("print_stats") or {}).get("state", "")
    tool = st.get("toolhead") or {}
    carto = st.get("cartographer")
    return {
        "moonraker": info is not None,
        "klippy_state": (info or {}).get("state", "unknown"),
        "klippy_message": (info or {}).get("state_message", err or ""),
        "print_state": state,
        "printing": state in ("printing", "paused"),
        "homed_axes": tool.get("homed_axes", ""),
        "z_min": (tool.get("axis_minimum") or [None, None, None])[2],
        "cartographer": carto,
        "extra_file": os.path.exists(EXTRA_DST),
        "stream": hub.status,
    }


# --------------------------------------------------------------------------------------
# Sample hub: one Klipper connection, fanned out to every open page
# --------------------------------------------------------------------------------------

class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.clients = set()
        self.status = {"t": "status", "mode": "offline", "msg": "Connecting to Klipper..."}
        self.test = {"t": "test", "ev": "idle"}
        self.health = {"t": "health", "ev": "idle"}
        self.wake = threading.Event()

    def join(self):
        q = queue.Queue(maxsize=400)
        with self.lock:
            q.put_nowait(self.status)
            q.put_nowait(self.test)
            q.put_nowait(self.health)
            self.clients.add(q)
        self.wake.set()
        return q

    def leave(self, q):
        with self.lock:
            self.clients.discard(q)

    def watched(self):
        return bool(self.clients)

    def publish(self, msg):
        with self.lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(msg)
                except queue.Full:  # a page that stopped reading; its request thread ends on None
                    self.clients.discard(q)
                    try:
                        q.get_nowait()
                        q.put_nowait(None)
                    except (queue.Empty, queue.Full):
                        pass

    def set_status(self, mode, msg=""):
        status = {"t": "status", "mode": mode, "msg": msg}
        if status != self.status:
            self.status = status
            self.publish(status)

    def set_health(self, **fields):
        self.health = dict(fields, t="health")
        self.publish(self.health)

    def set_test(self, **fields):
        self.test = dict(fields, t="test")
        self.publish(self.test)


hub = Hub()


class Klippy:
    """Line reader/writer for Klipper's API socket (JSON messages ending in 0x03)."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(path)
        self.sock.settimeout(1)
        self.buf = b""

    def send(self, msg):
        self.sock.sendall(json.dumps(msg).encode() + b"\x03")

    def read(self):
        """Next message, or None after a second of silence."""
        while b"\x03" not in self.buf:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return None
            if not chunk:
                raise OSError("Klipper closed the connection")
            self.buf += chunk
        raw, self.buf = self.buf.split(b"\x03", 1)
        return json.loads(raw.decode("utf-8", "replace"))

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def find_uds():
    if _uds_override:
        return _uds_override
    for path in UDS_PATHS:
        if os.path.exists(path):
            return path
    raise OSError("Klipper's API socket was not found (tried %s)" % ", ".join(UDS_PATHS))


def stream_session():
    """One connection to Klipper. Returns when nobody is watching; raises when the link drops."""
    k = Klippy(find_uds())
    try:
        k.send({"id": 1, "method": "cartographer_live/subscribe",
                "params": {"response_template": {"key": "carto"}}})
        live = None
        next_poll = 0.0
        last_sample = time.monotonic()
        idle_since = None
        while True:
            if hub.watched():
                idle_since = None
            else:
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since > 5:
                    return  # closing the socket lets the probe drop back to its idle rate
            now = time.monotonic()
            if live is False and now >= next_poll:
                next_poll = now + 0.2
                k.send({"id": 2, "method": "objects/query", "params": {"objects": {"cartographer": ["mcu"]}}})
            msg = k.read()
            if msg is None:
                if live and time.monotonic() - last_sample > 3:
                    hub.set_status("live", "No samples are arriving from the probe.")
                continue
            if msg.get("id") == 1:
                live = "error" not in msg
                if live:
                    hub.set_status("live")
                continue
            if msg.get("key") == "carto":
                samples = (msg.get("params") or {}).get("samples") or []
                if samples:
                    last_sample = time.monotonic()
                    hub.set_status("live")
                    hub.publish({"t": "s", "d": samples})
                continue
            if msg.get("id") == 2:
                status = (msg.get("result") or {}).get("status") or {}
                sample = ((status.get("cartographer") or {}).get("mcu") or {}).get("last_sample")
                if not sample:
                    hub.set_status("offline", "Klipper is running, but the Cartographer probe is not reporting. "
                                              "Check that Klipper is ready and [cartographer] is configured.")
                    continue
                pos = sample.get("position") or {}
                hub.set_status("poll")
                hub.publish({"t": "s", "d": [[sample.get("time"), sample.get("frequency"), sample.get("temperature"),
                                              pos.get("x"), pos.get("y"), pos.get("z"), sample.get("raw_count")]]})
    finally:
        k.close()


def stream_loop():
    while True:
        hub.wake.wait()
        hub.wake.clear()
        while hub.watched():
            try:
                stream_session()
            except (OSError, ValueError) as e:
                hub.set_status("offline", "Not connected to Klipper: %s" % e)
                time.sleep(2)


# --------------------------------------------------------------------------------------
# Touch test
# --------------------------------------------------------------------------------------

_test_lock = threading.Lock()


def drain(q):
    rows = []
    while True:
        try:
            msg = q.get_nowait()
        except queue.Empty:
            return rows
        if msg and msg.get("t") == "s":
            rows.extend(msg["d"])


def touch_runs(test_id):
    """TOUCH_RUNS with the test's id in each file name."""
    return [(label, "%s-%s%s" % (os.path.splitext(name)[0], test_id, os.path.splitext(name)[1]), feed)
            for label, name, feed in TOUCH_RUNS]


def touch_test(test_id):
    record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "id": test_id, "runs": [], "outcome": "running"}
    _results["touch"] = record
    try:
        step = lambda text: hub.set_test(ev="step", msg=text)
        for run, (label, filename, feed) in enumerate(touch_runs(test_id)):
            step("Homing (descent %d of %d)" % (run + 1, len(TOUCH_RUNS)))
            gcode("G28")
            step("Moving to Z%g" % TOUCH_START_Z)
            gcode("G90\nG1 Z%g F1200\nM400\nG4 P1000\nM400" % TOUCH_START_Z)
            hub.set_test(ev="run_start", run=run, label=label, file=filename,
                         msg="Descending at %s" % label)
            q = hub.join()  # a second copy of the descent, kept here for the data dump
            try:
                gcode("G90\nG1 Z%g F%d\nM400\nG4 P1000\nM400" % (TOUCH_END_Z, feed))
                time.sleep(0.3)  # let the last samples of the descent reach the page
            finally:
                hub.leave(q)
            hub.set_test(ev="run_stop", run=run, msg="Lifting")
            record["runs"].append({"label": label, "file": filename, "feedrate": feed, "rows": drain(q)})
            gcode("G90\nG1 Z%g F1200" % (TOUCH_START_Z if run + 1 < len(TOUCH_RUNS) else 10))
        record["outcome"] = "finished"
        hub.set_test(ev="done", msg="Touch test finished.")
    except DiagError as e:
        record["outcome"] = "stopped: %s" % e
        try:
            gcode("G90\nG1 Z10 F800", timeout=30)  # best effort: do not leave the nozzle on the bed
        except DiagError:
            pass
        hub.set_test(ev="error", msg=str(e))
    finally:
        _test_lock.release()


def start_touch_test():
    info = printer_info()
    if not info["moonraker"]:
        raise DiagError("Moonraker is not reachable, so the printer cannot be moved from here.")
    if info["klippy_state"] != "ready":
        raise DiagError("Klipper is not ready (%s)." % info["klippy_state"])
    if info["printing"]:
        raise DiagError("A print is in progress (%s). Run the touch test on an idle printer." % info["print_state"])
    if info["z_min"] is not None and info["z_min"] > TOUCH_END_Z:
        raise DiagError("The touch test moves to Z%g, but [stepper_z] position_min is %g. "
                        "Set position_min to -1 or lower to run it." % (TOUCH_END_Z, info["z_min"]))
    if not _test_lock.acquire(blocking=False):
        raise DiagError("A touch test is already running.")
    test_id = secrets.token_hex(4)
    hub.set_test(ev="begin", msg="Starting",
                 runs=[{"label": label, "file": name} for label, name, _ in touch_runs(test_id)])
    threading.Thread(target=touch_test, args=(test_id,), daemon=True).start()
    return {"started": True}


# --------------------------------------------------------------------------------------
# Health check
# --------------------------------------------------------------------------------------

_health_lock = threading.Lock()
_health_cancel = threading.Event()


def health_check(seconds=HEALTH_SECONDS, progress=None):
    """Record the stream for `seconds` with the printer still and look for probe faults."""
    if hub.status["mode"] != "live":
        raise DiagError("The health check needs the full-rate live stream.")
    if _test_lock.locked():
        raise DiagError("A touch test is running. Run the health check when it has finished.")
    if not _health_lock.acquire(blocking=False):
        raise DiagError("A health check is already running.")
    try:
        return _health_capture(seconds, progress)
    finally:
        _health_lock.release()


def _health_capture(seconds, progress):
    _health_cancel.clear()
    rows = []
    q = hub.join()
    try:
        start = time.monotonic()
        told = -1
        while time.monotonic() - start < seconds:
            if _health_cancel.is_set():
                raise DiagError("The health check was cancelled.")
            elapsed = int(time.monotonic() - start)
            if progress and elapsed != told:
                told = elapsed
                progress(elapsed)
            try:
                msg = q.get(timeout=1)
            except queue.Empty:
                continue
            if msg is None:
                break
            if msg.get("t") == "s":
                rows.extend(msg["d"])
    finally:
        hub.leave(q)
    if progress:
        progress(None)
    st = printer_objects("cartographer&stepper_enable&heater_bed&extruder&fan&print_stats")
    constants = ((st.get("cartographer") or {}).get("mcu") or {}).get("constants") or {}
    context = {
        "motors": any(((st.get("stepper_enable") or {}).get("steppers") or {}).values()),
        "bed_heater": ((st.get("heater_bed") or {}).get("target") or 0) > 0,
        "hotend_heater": ((st.get("extruder") or {}).get("target") or 0) > 0,
        "fan": ((st.get("fan") or {}).get("speed") or 0) > 0,
        "printing": (st.get("print_stats") or {}).get("state") in ("printing", "paused"),
    }
    report = analysis.analyse(rows, minimum_count=constants.get("minimum_count"), context=context)
    report["seconds"] = seconds
    # A five-minute capture is about 180,000 samples, so only the newest long one is kept
    kept = [h for h in _results["health"] if len(h["rows"]) < 50000 or len(rows) < 50000]
    _results["health"] = (kept + [{"time": time.strftime("%Y-%m-%d %H:%M:%S"), "report": report, "rows": rows}])[-3:]
    return report


def start_health(seconds):
    """Run a health check in the background; progress and the report go to the pages as events."""
    if seconds not in HEALTH_CHOICES:
        raise DiagError("Unknown health check length.")
    if _health_lock.locked():
        raise DiagError("A health check is already running.")

    def progress(elapsed):
        hub.set_health(ev="analysing" if elapsed is None else "progress", elapsed=elapsed, seconds=seconds)

    def worker():
        try:
            hub.set_health(ev="done", report=health_check(seconds, progress))
        except DiagError as e:
            hub.set_health(ev="error", msg=str(e))
        except Exception as e:
            hub.set_health(ev="error", msg="%s: %s" % (type(e).__name__, e))

    hub.set_health(ev="progress", elapsed=0, seconds=seconds)
    threading.Thread(target=worker, daemon=True).start()
    return {"started": True}


def cancel_health():
    _health_cancel.set()
    return {"cancelled": True}


# --------------------------------------------------------------------------------------
# Data dump
# --------------------------------------------------------------------------------------

def csv_text(rows, raw_count=False):
    """Samples as CSV in CARTOGRAPHER_STREAM's format (optionally with the raw count appended)."""
    cell = lambda v: "" if v is None else repr(v)
    lines = [CSV_HEADER + (",raw_count" if raw_count else "")]
    for r in rows:
        lines.append(",".join(cell(v) for v in (r[:7] if raw_count else r[:6])))
    return "\n".join(lines) + "\n"


def log_excerpt(path):
    """The lines of klippy.log's tail that bear on the probe, plus the latest MCU statistics."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - DUMP_LOG_TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    except OSError as e:
        return "klippy.log could not be read: %s\n" % e
    stats = [l for l in lines if l.startswith("Stats ")][-5:]
    picked = [l for l in lines if not l.startswith("Stats ") and DUMP_LOG_LINES.search(l)][-DUMP_LOG_MAX:]
    return ("# Lines from the last %d KB of %s that mention the probe, communication or errors.\n\n"
            % (DUMP_LOG_TAIL // 1024, path) + "\n".join(picked)
            + "\n\n# Latest MCU statistics\n\n" + "\n".join(stats) + "\n")


def macros_text(config):
    """The print start macros as they are written in the config files, in Klipper's own format."""
    out = []
    for section, options in config.items():
        if not DUMP_MACROS.search(section):
            continue
        out.append("[%s]" % section)
        for key, value in (options or {}).items():
            lines = str(value).split("\n")
            out.append("%s: %s" % (key, lines[0]) if lines[0] else "%s:" % key)
            out.extend("  " + l if l else "" for l in lines[1:])
        out.append("")
    return "\n".join(out)


def build_dump():
    """Return (filename, bytes) of a zip with every result this session has, for someone else to analyse."""
    notes = []
    if _health_lock.locked():
        notes.append("A health check was still running when this dump was made, so it is not included.")
    elif not _results["health"]:
        try:
            health_check()  # a dump without a capture is not much use
        except DiagError as e:
            notes.append("No health check is included: %s" % e)
    info, _ = moonraker("/printer/info")
    info = info or {}
    st = printer_objects("cartographer&configfile=settings,config&toolhead&print_stats&stepper_enable&heater_bed&extruder&fan"
                         "&mcu%20cartographer&mcu%20scanner&temperature_sensor%20cartographer")
    configfile = st.pop("configfile", None) or {}
    settings = configfile.get("settings") or {}
    macros = macros_text(configfile.get("config") or {})
    if not macros:
        notes.append("No PRINT_START or START_PRINT macro was found in the config.")
    plugin = [os.path.basename(p)[len("cartographer3d_plugin-"):-len(".dist-info")] for p in
              glob.glob(os.path.join(BASEDIR, "klippy-env", "lib", "python3*", "site-packages",
                                     "cartographer3d_plugin-*.dist-info"))]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    touch = _results["touch"]
    probe_mcu = st.get("mcu cartographer") or st.get("mcu scanner") or {}
    summary = {
        "tool": "Cartographer Diagnostics", "tool_version": TOOL_VERSION,
        "created": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "klipper_version": info.get("software_version"), "klippy_state": info.get("state"),
        "plugin_version": plugin[0] if plugin else None,
        "probe_firmware_version": probe_mcu.get("mcu_version"),
        "stream": hub.status.get("mode"), "live_addon_installed": os.path.exists(EXTRA_DST),
        "sample_columns": CSV_HEADER.split(",") + ["raw_count"],
        "health_checks": [h["time"] for h in _results["health"]],
        "touch_test": touch and {"time": touch["time"], "id": touch["id"], "outcome": touch["outcome"],
                                 "runs": [{k: r[k] for k in ("label", "file", "feedrate")} for r in touch["runs"]]},
        "notes": notes,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("summary.json", json.dumps(summary, indent=2))
        z.writestr("printer_status.json", json.dumps(st, indent=2))
        z.writestr("config.json", json.dumps({k: v for k, v in settings.items() if DUMP_SECTIONS.search(k)}, indent=2))
        if macros:
            z.writestr("print_start_macros.cfg", macros)
        for n, h in enumerate(_results["health"], 1):
            z.writestr("health_%d/report.json" % n, json.dumps(dict(h["report"], time=h["time"]), indent=2))
            z.writestr("health_%d/capture.csv" % n, csv_text(h["rows"], raw_count=True))
        for r in (touch or {}).get("runs", []):
            z.writestr("touch_test/" + r["file"], csv_text(r["rows"]))
        if info.get("log_file"):
            z.writestr("klippy_excerpt.log", log_excerpt(info["log_file"]))
    return "cartographer-diagnostics-%s.zip" % stamp, buf.getvalue()


# --------------------------------------------------------------------------------------
# Klipper add-on install
# --------------------------------------------------------------------------------------

def config_path():
    info, _ = moonraker("/printer/info")
    path = (info or {}).get("config_file") or os.path.join(BASEDIR, "printer_data", "config", "printer.cfg")
    if not os.path.isfile(path):
        raise DiagError("printer.cfg was not found at %s." % path)
    return path


def install_extra():
    """Copy the extra into Klipper and add its section to printer.cfg. Klipper must then restart."""
    if not os.path.isdir(os.path.dirname(EXTRA_DST)):
        raise DiagError("Klipper was not found at %s." % KLIPPER_DIR)
    try:
        shutil.copyfile(EXTRA_SRC, EXTRA_DST)
        cfg = config_path()
        with open(cfg, encoding="utf-8") as f:
            text = f.read()
        added = False
        if not re.search(r"^\s*\[cartographer_live\]", text, re.M):
            block = "%s\n\n" % EXTRA_SECTION
            m = re.search(r"^#\*# <-+ SAVE_CONFIG -+>", text, re.M)  # the saved block must stay last
            if m:
                text = text[:m.start()] + block + text[m.start():]
            else:
                text = text.rstrip("\n") + "\n\n" + block
            tmp = cfg + ".diag-tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            shutil.copymode(cfg, tmp)
            os.replace(tmp, cfg)
            added = True
    except OSError as e:
        raise DiagError("Could not install the add-on: %s" % e)
    return {"installed": True, "file": EXTRA_DST, "config": cfg, "section_added": added}


def restart_klipper():
    info = printer_info()
    if info["printing"]:
        raise DiagError("A print is in progress (%s). Restart Klipper when it has finished." % info["print_state"])
    _, err = moonraker("/printer/restart", "POST")
    if err:
        raise DiagError("Could not restart Klipper: %s Run RESTART from your printer's console." % err)
    return {"restarted": True}


def emergency_stop():
    _, err = moonraker("/printer/emergency_stop", "POST")
    if err:
        raise DiagError("Emergency stop was not accepted: %s" % err)
    return {"stopped": True}


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "CartographerDiagnostics/1"
    protocol_version = "HTTP/1.1"
    public = False
    extra_hosts = ()

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/info"):
            return  # polling noise
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    # -- access control: local network only, and no cross-site or DNS-rebinding requests --
    def allowed(self):
        if self.public:
            return True
        try:
            ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
            mapped = getattr(ip, "ipv4_mapped", None)
            ip = mapped or ip
            if not (ip.is_loopback or ip.is_private or ip.is_link_local):
                return False
        except ValueError:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        host = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.split(":")[0]
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            pass
        return ("." not in host or host.endswith((".local", ".lan", ".home", ".internal"))
                or host in (socket.gethostname().lower(), socket.getfqdn().lower()) or host in self.extra_hosts)

    def send_body(self, body, ctype, status=200, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, status=200):
        self.send_body(json.dumps(data).encode(), "application/json", status)

    def send_file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            return self.send_json({"error": "Not found"}, 404)
        self.send_body(body, ctype)

    def send_stream(self):
        """Server-sent events: every sample batch and status change, until the page goes away."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        q = hub.join()
        try:
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                if msg is None:
                    return
                self.wfile.write(b"data: " + json.dumps(msg, separators=(",", ":")).encode() + b"\n\n")
                self.wfile.flush()
        except OSError:
            pass
        finally:
            hub.leave(q)

    def do_GET(self):
        if not self.allowed():
            return self.send_json({"error": "This page is only available on the local network."}, 403)
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self.send_file(PAGE, "text/html; charset=utf-8")
            m = re.fullmatch(r"/resources/([A-Za-z0-9_-]+)\.(png|webp)", path)
            if m:
                return self.send_file(os.path.join(RESOURCES, "%s.%s" % m.groups()), "image/" + m.group(2))
            if path == "/api/stream":
                return self.send_stream()
            if path == "/api/info":
                return self.send_json(printer_info())
            if path == "/api/dump":
                name, body = build_dump()
                return self.send_body(body, "application/zip", extra={"Content-Disposition": 'attachment; filename="%s"' % name})
        except Exception as e:
            return self.send_json({"error": "%s: %s" % (type(e).__name__, e)}, 500)
        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        # The custom header cannot be sent cross-site without a CORS preflight, which is never granted
        if not self.allowed() or self.headers.get("X-Carto-Diagnostics") != "1":
            return self.send_json({"error": "This page is only available on the local network."}, 403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(min(length, 65536))
        except ValueError:
            return self.send_json({"error": "Bad request"}, 400)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        seconds = (query.get("seconds") or [str(HEALTH_SECONDS)])[0]
        actions = {"/api/touchtest": start_touch_test, "/api/health/cancel": cancel_health,
                   "/api/health": lambda: start_health(int(seconds) if seconds.isdigit() else 0), "/api/install-extra": install_extra,
                   "/api/restart": restart_klipper, "/api/emergency-stop": emergency_stop}
        fn = actions.get(urllib.parse.urlsplit(self.path).path)
        if fn is None:
            return self.send_json({"error": "Not found"}, 404)
        try:
            return self.send_json(fn())
        except DiagError as e:
            return self.send_json({"error": str(e)}, 409)
        except Exception as e:
            return self.send_json({"error": "%s: %s" % (type(e).__name__, e)}, 500)


def main():
    global _uds_override
    ap = argparse.ArgumentParser(description="Cartographer Diagnostics")
    ap.add_argument("--host", default="0.0.0.0", help="address to listen on (default: all interfaces)")
    ap.add_argument("--port", type=int, default=4002)
    ap.add_argument("--klippy-uds", metavar="PATH", help="Klipper API socket (default: found automatically)")
    ap.add_argument("--install-extra", action="store_true",
                    help="install the full-rate stream add-on into Klipper and printer.cfg, then exit")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="extra hostname the page may be opened under (repeatable)")
    ap.add_argument("--public", action="store_true",
                    help="answer clients outside the local network too (not recommended)")
    args = ap.parse_args()

    if args.install_extra:
        try:
            res = install_extra()
        except DiagError as e:
            sys.exit(str(e))
        print("Installed %s" % res["file"])
        print(("Added %s to %s" if res["section_added"] else "%s was already in %s") % (EXTRA_SECTION, res["config"]))
        print("Run RESTART from your printer's console to load it.")
        return

    _uds_override = args.klippy_uds
    Handler.public = args.public
    Handler.extra_hosts = tuple(h.lower() for h in args.allow_host)
    threading.Thread(target=stream_loop, daemon=True).start()

    ThreadingHTTPServer.daemon_threads = True
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as e:
        sys.exit("Could not listen on %s:%d - %s" % (args.host, args.port, e))

    addr = "localhost"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # no packet is sent; this only picks the outgoing interface
        addr = s.getsockname()[0]
        s.close()
    except OSError:
        pass
    print("Cartographer Diagnostics is running.")
    print("  Open http://%s:%d in a browser on the same network." % (addr, args.port))
    print("  Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
