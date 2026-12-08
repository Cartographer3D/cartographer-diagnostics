# Cartographer Diagnostics

A small web page, served from your printer, that shows the Cartographer probe's
sample stream live and checks it for faults.

- **Live stream** - the probe's frequency readings as they arrive (about 600 a second),
  with noise, coil temperature, sample rate and toolhead Z.
- **Health check** - records 10 seconds (or 5 minutes) with the printer still and looks
  for the signs of a faulty probe.
- **Data dump** - a zip of the results, probe config and log excerpts for someone else
  to analyse.
- **Touch test** - runs the `TAP_DATA` moves from
  [tools.cartographer3d.com/touchtest](https://tools.cartographer3d.com/touchtest) and
  plots frequency against Z while it happens. The recordings download as CSV in the
  same format as `CARTOGRAPHER_STREAM`.

It needs only the system `python3` (standard library), Klipper with the
[Cartographer plugin](https://github.com/Cartographer3D/cartographer3d-plugin), and Moonraker.

## Install

```bash
cd ~
git clone https://github.com/Cartographer3D/cartographer-diagnostics.git
```

## Run

```bash
python3 ~/cartographer-diagnostics/web_diagnostics.py
```

Then open `http://<printer-ip>:4002` in a browser on the same network. Press Ctrl+C to stop.

| Option | Meaning |
|---|---|
| `--port 4002` | Port to listen on |
| `--host 0.0.0.0` | Address to listen on |
| `--klippy-uds PATH` | Klipper API socket, if it is not found automatically |
| `--allow-host NAME` | Extra hostname the page may be opened under |
| `--public` | Answer clients outside the local network (not recommended) |

## The live-stream add-on

Klipper on its own only publishes the probe's latest reading about four times a second.
To see every sample, the tool installs a small Klipper extra,
[`klipper/cartographer_live.py`](klipper/cartographer_live.py). Use the **Install add-on**
button on the page, or:

```bash
python3 ~/cartographer-diagnostics/web_diagnostics.py --install-extra
```

This copies the file into `klipper/klippy/extras`, adds `[cartographer_live]` to
`printer.cfg`, and needs one Klipper `RESTART`. The probe is only asked to stream at
full rate while the page is open.

To remove it, delete `[cartographer_live]` from `printer.cfg`, delete
`klipper/klippy/extras/cartographer_live.py`, and restart Klipper.

## Health check

| Check | What it looks for | Typical cause |
|---|---|---|
| Sensor errors | Shorted/open coil, "not ready" or over-range readings | Damaged coil, cracked joint, coil touching metal |
| Sample delivery | Gaps in the sample timestamps | USB cable, CAN wiring or termination |
| Spikes | Single samples far from their neighbours | Loose connector, bursts of electrical noise |
| Noise | Standard deviation of the reading | Interference, poor coil connection |
| Level shifts | The baseline jumping between levels | Intermittent contact, loose metal near the coil |
| Interference | A steady tone between 5 Hz and half the sample rate | Mains pickup, heater or fan PWM, steppers |
| Drift | A steady trend while nothing moves | Warming or cooling, coil mount moving |
| Coil temperature | Implausible or jumping thermistor reading | Open, shorted or noisy thermistor |

The **extended check** records for 5 minutes instead of 10 seconds. It adds a
"Noise over time" check (noise that comes and goes, such as a heater cycling or an
intermittent connection) and a chart of how the reading wandered through the capture.
Drift that comes with a change in coil temperature is reported as information, not as a
fault.

The result says whether motors, heaters and the fan were on, so a run with them on can
be compared against a run with them off.

The limits are constants at the top of [`analysis.py`](analysis.py). They were set from a
single healthy probe (standard deviation about 15 Hz at 2.94 MHz) and are starting
points, not official limits.

## Touch test

The touch test moves the printer: it homes, then lowers the nozzle from Z5 to Z-0.5
twice (2 mm/s, then 3.3 mm/s), pressing the nozzle about 0.5 mm into the bed. It needs a
loaded scan model (for homing), `position_min` of -0.5 or lower on `[stepper_z]`, a clear
bed and a clean nozzle. An emergency stop button is shown while it runs.

## Data dump

**Download data dump** saves a zip that someone else can analyse:

| File | Contents |
|---|---|
| `summary.json` | Tool, Klipper, plugin and probe firmware versions, and what the zip contains |
| `health_N/report.json` | Each health check from this session (the last three) |
| `health_N/capture.csv` | The raw samples behind it, with the raw count as a last column |
| `touch_test/*.csv` | The last touch test's descents, in `CARTOGRAPHER_STREAM` format. Each test's files share a random id (`tapdata2mms-1a2b3c4d.csv`) so uploads stay unique |
| `printer_status.json` | Probe, toolhead, heater and MCU status from Klipper |
| `config.json` | The probe, Z stepper, bed mesh and homing config sections |
| `print_start_macros.cfg` | Any `PRINT_START` / `START_PRINT` macros, as written in the config |
| `klippy_excerpt.log` | Lines from the end of `klippy.log` about the probe, communication and errors |

If no health check has been run yet, one is recorded first. The config sections include
the probe's serial or CAN ID. Results are held in memory, so they are lost when
`web_diagnostics.py` stops.

## Safety

The page can move the printer, restart Klipper and edit `printer.cfg`, and it has no
login. By default it only answers clients on the local network and rejects cross-site
requests. Do not expose it to the internet.

## Licence

GPL-3.0. See [LICENSE](LICENSE).
