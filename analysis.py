"""Health checks on a stationary capture of the Cartographer sample stream.

analyse(rows, ...) takes samples [time, frequency, temperature, x, y, z, raw_count]
recorded while the toolhead is still, and looks for the faults an eddy-current
(LDC1612 + coil) probe shows when something is wrong:

  sensor errors   the converter reporting a shorted/open coil or "not ready"
  sample delivery samples lost between probe and host (USB/CAN trouble)
  noise           the reading is much less steady than a healthy probe
  spikes          isolated wild samples (loose connector, EMI bursts)
  level shifts    the reading jumping between two levels (intermittent contact)
  interference    a steady tone riding on the reading (heater/fan PWM, mains, steppers)
  drift           the reading wandering while nothing moves
  temperature     the coil thermistor reading nonsense or jumping
  noise over time (captures of 30 s or more) noise that comes and goes

The limits below were set from one healthy probe idling over a bed
(sigma about 15 Hz at 2.94 MHz, 607 samples a second). They are starting
points: tighten or loosen them as known-good and known-bad probes are measured.
"""

import cmath
import math
import statistics

# -- limits ----------------------------------------------------------------------------
NOISE_SIGMA_WARN_HZ = 45.0      # healthy idle sigma is about 15 Hz
NOISE_SIGMA_BAD_HZ = 150.0
SPIKE_MIN_HZ = 150.0            # a spike is this far, and SPIKE_SIGMAS robust sigmas, from the local median
SPIKE_SIGMAS = 8.0
SPIKE_BAD_PER_10K = 5.0         # more than this many spikes per 10,000 samples is a fault, fewer a warning
GAP_FACTOR = 2.5                # an interval this many times the usual one means samples were lost
LOST_BAD_PERCENT = 1.0
MIN_FULL_RATE_HZ = 100.0
SHIFT_WARN_HZ = 60.0            # jump between neighbouring block medians
SHIFT_BAD_HZ = 200.0
SHIFT_BLOCK_S = 0.25
TONE_WARN_HZ = 12.0             # amplitude of a steady tone
TONE_BAD_HZ = 40.0
TONE_MIN_HZ = 5.0              # slowest tone looked for
TONE_FLOOR_RATIO = 8.0          # ...and it must stand this far above the spectrum's median level
DRIFT_WARN_HZ = 80.0            # change over the capture, from the fitted trend
DRIFT_BAD_HZ = 400.0
TEMP_MIN_C, TEMP_MAX_C = -10.0, 120.0
TEMP_JUMP_WARN_C = 1.5          # jump of the thermistor reading from one sample to the next
MOVE_TOLERANCE_MM = 0.01
SEGMENT_S = 10.0                # long captures are also judged in pieces this long
SEGMENT_MIN_DURATION_S = 30.0
UNSTEADY_WARN_RATIO = 1.8       # noisiest piece against the typical piece
UNSTEADY_BAD_RATIO = 4.0
THERMAL_DRIFT_MIN_C = 0.5       # drift with at least this much coil temperature change is put down to temperature
MIN_SAMPLES = 200

COUNT_SHORTED = 0xFFFFFFF
COUNTS_NOT_READY = (0, 83887360)
COUNT_RANGE_FACTOR = 1.35       # the plugin rejects counts above minimum_count * this

ORDER = {"ok": 0, "info": 0, "warn": 1, "bad": 2}


def _check(key, title, status, value, detail):
    return {"id": key, "title": title, "status": status, "value": value, "detail": detail}


def _hz(v):
    return "%s Hz" % format(round(v), ",") if abs(v) >= 100 else "%.1f Hz" % v


def _fft(values):
    """Radix-2 FFT of a list whose length is a power of two."""
    n = len(values)
    out = [complex(v) for v in values]
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            out[i], out[j] = out[j], out[i]
    size = 2
    while size <= n:
        step = cmath.exp(-2j * math.pi / size)
        for start in range(0, n, size):
            w = 1 + 0j
            for k in range(start, start + size // 2):
                a, b = out[k], out[k + size // 2] * w
                out[k], out[k + size // 2] = a + b, a - b
                w *= step
        size *= 2
    return out


def _trend(t, f):
    """Least-squares slope (Hz per second) and the residuals around the fitted line."""
    n = len(t)
    mt, mf = sum(t) / n, sum(f) / n
    den = sum((x - mt) ** 2 for x in t)
    slope = sum((x - mt) * (y - mf) for x, y in zip(t, f)) / den if den else 0.0
    return slope, [y - mf - slope * (x - mt) for x, y in zip(t, f)]


def _dominant_tone(resid, rate):
    """(frequency, amplitude, ratio to the median level) of the strongest steady tone, or None."""
    n = 1 << (len(resid).bit_length() - 1)
    if n < 256:
        return None
    seg = resid[-n:]
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1)) for i in range(n)]
    spec = _fft([v * w for v, w in zip(seg, window)])
    gain = sum(window) / 2.0
    first = max(3, int(math.ceil(TONE_MIN_HZ * n / rate)))  # slower changes belong to drift and level shifts
    amps = [abs(spec[k]) / gain for k in range(first, n // 2)]
    floor = statistics.median(amps) or 1e-9
    peak = max(range(len(amps)), key=amps.__getitem__)
    return (peak + first) * rate / n, amps[peak], amps[peak] / floor


def analyse(rows, minimum_count=None, context=None):
    """Return {"verdict", "summary", "checks": [...], "stats": {...}} for a stationary capture."""
    rows = [r for r in rows if r and r[0] is not None and r[1] is not None]
    checks = []
    result = {"checks": checks, "stats": {"samples": len(rows)}, "context": context or {}}

    def finish():
        worst = max((c["status"] for c in checks), key=ORDER.__getitem__, default="ok")
        result["verdict"] = worst if worst in ("warn", "bad") else "ok"
        problems = [c["title"] for c in checks if c["status"] in ("warn", "bad")]
        result["summary"] = ("No problems found." if not problems else
                             "%s: %s." % ("Fault found" if result["verdict"] == "bad" else "Worth a look",
                                          ", ".join(problems).lower()))
        return result

    if len(rows) < MIN_SAMPLES:
        checks.append(_check("capture", "Capture", "bad", "%d samples" % len(rows),
                             "Too few samples arrived to analyse. The probe is not streaming at full rate; "
                             "check that Klipper is ready and the probe is connected."))
        return finish()

    t = [r[0] for r in rows]
    freq = [r[1] for r in rows]
    temp = [r[2] for r in rows if r[2] is not None]
    raw = [r[6] for r in rows if len(r) > 6 and r[6] is not None]
    duration = t[-1] - t[0]

    # -- was it really stationary? ---------------------------------------------------
    moved = 0.0
    for axis in (3, 4, 5):
        vals = [r[axis] for r in rows if r[axis] is not None]
        if vals:
            moved = max(moved, max(vals) - min(vals))
    if moved > MOVE_TOLERANCE_MM:
        checks.append(_check("capture", "Capture", "bad", "moved %.2f mm" % moved,
                             "The toolhead moved during the capture, so the noise figures would only show the "
                             "movement. Run the check again with the printer still."))
        return finish()

    # -- sensor errors ---------------------------------------------------------------
    shorted = sum(1 for c in raw if c == COUNT_SHORTED)
    not_ready = sum(1 for c in raw if c in COUNTS_NOT_READY)
    over = sum(1 for c in raw if minimum_count and c != COUNT_SHORTED and c > minimum_count * COUNT_RANGE_FACTOR)
    if shorted:
        checks.append(_check("sensor", "Sensor errors", "bad", "%d of %d" % (shorted, len(raw)),
                             "The converter reported a shorted or disconnected coil. This is a hardware fault: "
                             "a damaged coil, a cracked solder joint, or debris bridging the coil."))
    elif not_ready:
        checks.append(_check("sensor", "Sensor errors", "bad", "%d of %d" % (not_ready, len(raw)),
                             "The converter returned 'not ready' readings. Seen briefly at power-up; if it "
                             "persists the sensor is not oscillating, usually a coil or power problem."))
    elif over:
        checks.append(_check("sensor", "Sensor errors", "bad", "%d of %d" % (over, len(raw)),
                             "Readings were above the highest frequency the firmware accepts. The coil is "
                             "touching or almost touching metal, or its inductance has changed (damage)."))
    else:
        checks.append(_check("sensor", "Sensor errors", "ok", "none",
                             "Every sample was a valid reading."))
    valid = [i for i, r in enumerate(rows)
             if len(r) <= 6 or r[6] is None or (r[6] != COUNT_SHORTED and r[6] not in COUNTS_NOT_READY)]
    if len(valid) < MIN_SAMPLES:
        return finish()
    vt, vf = [t[i] for i in valid], [freq[i] for i in valid]

    # -- sample delivery -------------------------------------------------------------
    dts = [b - a for a, b in zip(t, t[1:])]
    med_dt = statistics.median(dts)
    rate = 1.0 / med_dt if med_dt > 0 else 0.0
    gaps = [d for d in dts if d > med_dt * GAP_FACTOR]
    lost = sum(int(round(d / med_dt)) - 1 for d in gaps)
    lost_pct = 100.0 * lost / (len(rows) + lost)
    result["stats"].update(rate=round(rate, 1), duration=round(duration, 2), lost=lost)
    if rate < MIN_FULL_RATE_HZ:
        checks.append(_check("delivery", "Sample delivery", "bad", "%.0f samples/s" % rate,
                             "The probe is not streaming at full rate, so this capture cannot show its noise."))
    elif gaps:
        checks.append(_check(
            "delivery", "Sample delivery", "bad" if lost_pct > LOST_BAD_PERCENT else "warn",
            "%d lost (%.2f%%)" % (lost, lost_pct),
            "%d gap%s in the stream, the longest %.0f ms. Samples are being lost between the probe and the host: "
            "look at the USB cable or CAN wiring and termination, and at 'bytes_retransmit' in klippy.log."
            % (len(gaps), "" if len(gaps) == 1 else "s", max(gaps) * 1000)))
    else:
        checks.append(_check("delivery", "Sample delivery", "ok", "%.0f samples/s" % rate,
                             "No samples were lost in %.1f seconds." % duration))

    # -- spikes: isolated samples far from their neighbours ---------------------------
    n = len(vf)
    half = 12
    devs = []
    for i, v in enumerate(vf):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        devs.append(abs(v - sorted(vf[lo:hi])[(hi - lo) // 2]))
    # Spread measured around the local median, so slow drift in a long capture does not hide spikes
    robust_sigma = 1.4826 * sorted(devs)[n // 2]
    limit = max(SPIKE_MIN_HZ, SPIKE_SIGMAS * robust_sigma)
    spikes, clean_t, clean_f, worst_spike = 0, [], [], 0.0
    for i, v in enumerate(vf):
        dev = devs[i]
        if dev > limit:
            spikes += 1
            worst_spike = max(worst_spike, dev)
        else:
            clean_t.append(vt[i])
            clean_f.append(v)
    per_10k = 10000.0 * spikes / n
    if spikes:
        checks.append(_check(
            "spikes", "Spikes", "bad" if per_10k > SPIKE_BAD_PER_10K else "warn",
            "%d (largest %s)" % (spikes, _hz(worst_spike)),
            "Single samples jumped far from the readings around them. Typical of a loose or oxidised connector, "
            "a damaged cable, or bursts of electrical noise (stepper or heater wiring routed beside the probe cable)."))
    else:
        checks.append(_check("spikes", "Spikes", "ok", "none",
                             "No sample was more than %s from its neighbours." % _hz(limit)))
    if len(clean_f) < MIN_SAMPLES:
        return finish()

    # -- trend and baseline --------------------------------------------------------------
    # The slow part of the signal (trend, then the median of each quarter-second) is judged by the
    # drift and level-shift checks; noise and interference are measured on what is left, so one
    # fault is not reported three times.
    slope, resid = _trend(clean_t, clean_f)
    drift = slope * duration
    blocks, fast, start, bucket = [], [], clean_t[0], []

    def close_block():
        if bucket:
            mid = statistics.median(bucket)
            fast.extend(v - mid for v in bucket)
            if len(bucket) >= 10:
                blocks.append((mid, statistics.pstdev(bucket), len(bucket)))

    for x, v in zip(clean_t, resid):
        if x - start >= SHIFT_BLOCK_S:
            close_block()
            start, bucket = x, []
        bucket.append(v)
    close_block()

    # -- noise ---------------------------------------------------------------------------
    sigma = math.sqrt(sum(v * v for v in fast) / len(fast))
    sr = sorted(fast)
    band = sr[int(len(sr) * 0.995)] - sr[int(len(sr) * 0.005)]
    mean = sum(clean_f) / len(clean_f)
    result["stats"].update(mean=round(mean, 1), sigma=round(sigma, 2), band=round(band, 1),
                           ppm=round(1e6 * sigma / mean, 2), drift=round(drift, 1), spikes=spikes)
    status = "bad" if sigma > NOISE_SIGMA_BAD_HZ else "warn" if sigma > NOISE_SIGMA_WARN_HZ else "ok"
    checks.append(_check(
        "noise", "Noise", status, "σ %s (%.1f ppm)" % (_hz(sigma), 1e6 * sigma / mean),
        ("The reading is steady: 99%% of samples fall within a %s band." % _hz(band)) if status == "ok" else
        "The reading is much less steady than a healthy probe (about 15 Hz): 99%% of samples span %s. "
        "Broad noise like this points to electrical interference or a poor coil connection. Run the check "
        "again with motors, heaters and fans off to see whether one of them is the source." % _hz(band)))

    # -- level shifts: the reading sitting at different levels at different times -----
    step = max((abs(b[0] - a[0]) for a, b in zip(blocks, blocks[1:])), default=0.0)
    if blocks:  # a noisy reading moves its block medians by chance; do not call that a shift
        chance = 1.77 * statistics.median(b[1] for b in blocks) / math.sqrt(statistics.median(b[2] for b in blocks))
    else:
        chance = 0.0
    warn_at = max(SHIFT_WARN_HZ, 6 * chance)
    status = "bad" if step > max(SHIFT_BAD_HZ, warn_at) else "warn" if step > warn_at else "ok"
    checks.append(_check(
        "shifts", "Level shifts", status, _hz(step),
        "The baseline stayed at one level." if status == "ok" else
        "The baseline jumped by %s between one quarter-second and the next while nothing moved. Sudden steps "
        "suggest an intermittent connection in the coil or its cable, or something metallic moving near the "
        "coil (a loose fan shroud, wiring or the nozzle)." % _hz(step)))

    # -- steady interference -----------------------------------------------------------
    tone = _dominant_tone(fast, rate)
    if tone is None:
        checks.append(_check("tone", "Interference", "info", "not measured", "The capture was too short."))
    else:
        tone_f, tone_a, ratio = tone
        strong = ratio >= TONE_FLOOR_RATIO
        status = "bad" if strong and tone_a > TONE_BAD_HZ else "warn" if strong and tone_a > TONE_WARN_HZ else "ok"
        result["stats"].update(tone_hz=round(tone_f, 1), tone_amplitude=round(tone_a, 2))
        checks.append(_check(
            "tone", "Interference", status,
            "none" if status == "ok" else "%.1f Hz tone, ±%s" % (tone_f, _hz(tone_a)),
            "No steady tone stands out of the noise." if status == "ok" else
            "A regular ripple at about %.1f Hz rides on the reading (anything above %.0f Hz appears folded down). "
            "Steady tones come from something switching nearby: 50/60 Hz mains pickup, heater or fan PWM, or "
            "stepper drivers. Switch those off one at a time and re-run to find the source."
            % (tone_f, rate / 2)))

    # -- drift ---------------------------------------------------------------------------
    temp_change = (temp[-1] - temp[0]) if len(temp) > 1 else 0.0
    status = "bad" if abs(drift) > DRIFT_BAD_HZ else "warn" if abs(drift) > DRIFT_WARN_HZ else "ok"
    result["stats"].update(temp_change=round(temp_change, 2))
    if status != "ok" and abs(temp_change) >= THERMAL_DRIFT_MIN_C:
        checks.append(_check(
            "drift", "Drift", "info", "%+.0f Hz in %.0f s" % (drift, duration),
            "The reading moved steadily, and the coil temperature changed %+.2f °C over the same time (about %+.0f Hz "
            "per °C). Drift that follows temperature is expected and is what temperature compensation corrects; "
            "repeat the check at a stable temperature to judge drift on its own." % (temp_change, drift / temp_change)))
    else:
        checks.append(_check(
            "drift", "Drift", status, "%+.0f Hz in %.0f s" % (drift, duration),
            "The reading held its level." if status == "ok" else
            "The reading moved steadily while the toolhead was still (coil temperature changed %+.2f °C). Some drift "
            "is normal while the bed, hotend or coil is warming or cooling; on a printer at a stable temperature it "
            "suggests the coil or its mount is moving, or the sensor is unstable." % temp_change))

    # -- long captures: does the noise come and go? --------------------------------------
    if duration >= SEGMENT_MIN_DURATION_S:
        temps = [(r[0], r[2]) for r in rows if r[2] is not None]
        timeline, seg_start, i, k = [], clean_t[0], 0, 0
        while i < len(clean_t):
            j = i
            while j < len(clean_t) and clean_t[j] - seg_start < SEGMENT_S:
                j += 1
            if j - i >= MIN_SAMPLES:
                seg_fast, seg_freq = fast[i:j], clean_f[i:j]
                seg_temp = []
                while k < len(temps) and temps[k][0] < seg_start + SEGMENT_S:
                    seg_temp.append(temps[k][1])
                    k += 1
                timeline.append([round(seg_start - clean_t[0], 1), round(sum(seg_freq) / len(seg_freq), 1),
                                 round(math.sqrt(sum(v * v for v in seg_fast) / len(seg_fast)), 2),
                                 round(sum(seg_temp) / len(seg_temp), 2) if seg_temp else None])
            seg_start += SEGMENT_S
            i = j
        result["timeline"] = timeline
        if len(timeline) >= 3:
            sigmas = [seg[2] for seg in timeline]
            typical = statistics.median(sigmas) or 1e-9
            worst = max(range(len(sigmas)), key=sigmas.__getitem__)
            ratio = sigmas[worst] / typical
            status = "bad" if ratio > UNSTEADY_BAD_RATIO else "warn" if ratio > UNSTEADY_WARN_RATIO else "ok"
            result["stats"].update(sigma_min=min(sigmas), sigma_max=max(sigmas))
            checks.append(_check(
                "steady", "Noise over time", status, "σ %s to %s" % (_hz(min(sigmas)), _hz(max(sigmas))),
                ("The noise stayed at the same level through all %d ten-second pieces." % len(timeline))
                if status == "ok" else
                "The noise was %.1f times its usual level around %.0f s into the capture. Noise that comes and goes "
                "points to something switching on and off (a heater or fan cycling, a motor moving) or an "
                "intermittent connection that only shows now and then." % (ratio, timeline[worst][0])))

    # -- thermistor ----------------------------------------------------------------------
    if temp:
        t_lo, t_hi = min(temp), max(temp)
        if t_lo < TEMP_MIN_C or t_hi > TEMP_MAX_C:
            checks.append(_check("temp", "Coil temperature", "bad", "%.1f to %.1f °C" % (t_lo, t_hi),
                                 "The coil thermistor reads outside any plausible range: it is open, shorted "
                                 "or damaged. Temperature compensation will be wrong."))
        elif max((abs(b - a) for a, b in zip(temp, temp[1:])), default=0.0) > TEMP_JUMP_WARN_C:
            checks.append(_check("temp", "Coil temperature", "warn", "%.1f to %.1f °C" % (t_lo, t_hi),
                                 "The thermistor reading jumped between one sample and the next, which a real "
                                 "temperature cannot do. The thermistor or its connection is noisy."))
        else:
            checks.append(_check(
                "temp", "Coil temperature", "ok",
                "%.1f °C" % (sum(temp) / len(temp)) if t_hi - t_lo < 0.5 else "%.1f to %.1f °C" % (t_lo, t_hi),
                "The thermistor reading is plausible and changes smoothly."))
    return finish()
