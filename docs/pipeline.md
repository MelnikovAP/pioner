# PIONER — AO / AI Pipeline Specification

This document is the technical reference for the data-acquisition pipeline of
the PIONER chip nanocalorimeter (formerly `nanocal`). It describes the path of
a single experiment from the user-supplied program to a curated DataFrame of
engineering units. It is meant to be read top-to-bottom by anyone who plans to
modify the back-end or to interface with it.

> Time conventions: profile programs are expressed in **milliseconds**.
> Internal arrays for AO/AI scans are in **seconds** (rate × seconds = samples).
> Voltages everywhere are in **volts** unless explicitly mentioned.

---

## 1. Hardware overview

* **DAQ board**: Measurement Computing USB-DAQ (`uldaq` driver). Six AI
  channels (0..5) and four AO channels (0..3) at up to 1 MS/s. Default
  scan rate `fs = 20 kHz` (see `src/pioner/settings/default_settings.json`,
  `ExperimentSettings.Scan.SampleRate`). The half-buffer flip protocol
  (§3) requires `fs` to be **even**; non-even values are rejected at
  `_collect_finite_ai` and `start_ring_buffer`.
* **Chip**: thin-film calorimeter with two heaters (sample + guard), a
  thermopile (Utpl), an AD595 cold-junction sensor, and a high-resolution
  modulation channel (Umod). Heater nominal R ≈ 1700 Ω; a series sense
  resistor (~1700 Ω) puts a voltage proportional to heater current on AI ch0.
* **Conditioning electronics**: instrumentation amplifiers (`Gain Utpl ≈ 11`,
  `Gain Umod ≈ 121`). AI ch0 is the node after the series sense resistor -- a
  voltage proportional to heater current, read as an uncalibrated proxy
  (production `ihtr1 = 1`), not a calibrated shunt (see §8).
* **Analog range**: the JSON setting `RangeId = 5` selects `BIPxxVOLTS = ±10 V`
  (see `mock_uldaq.Range`). `AoDeviceHandler.set_voltage` and `.scan` reject
  any value or buffer peak outside the range with a `ValueError`
  (`_RANGE_MAX_VOLTAGE` table in `back/ao_device.py`). This is a hardware-
  layer guard; the chip-specific `safe_voltage` (default 8 V) is enforced
  upstream by `modes._program_to_voltage`.

Channel layout (named in `pioner.shared.channels`):

| AO ch | Const          | Purpose                                  | AI ch | Const             | Purpose                                |
|-------|----------------|------------------------------------------|-------|-------------------|----------------------------------------|
| 0     | `SHUNT_BIAS_AO`| shunt-path bias (~0.1 V)                 | 0     | `HEATER_CURRENT_AI`| heater current (V proxy; not a calibrated shunt) |
| 1     | `HEATER_AO`    | **heater drive (DC + AC)**               | 1     | `UMOD_AI`         | Umod (high-resolution thermopile, gain 121) |
| 2     | `GUARD_AO`     | guard heater / trigger                   | 3     | `AD595_AI`        | AD595 cold-junction (Taux)             |
| 3     | `SPARE_AO`     | spare                                    | 4     | `UTPL_AI`         | Utpl (standard thermopile, gain 11)    |
|       |                |                                          | 5     | `UHTR_AI`         | heater-side drive feedback (the `Rhtr` formula in §6/§10 needs `V_AI5 − V_AI0 = I·R_heater`, so this is the total drive to GND, not the V across the heater alone) |

The mapping above is **the contract** between front-end, mode classes, and
calibration. Changing it requires touching `pioner.back.modes.apply_calibration`,
`pioner.shared.channels`, and the GUI's `mainWindow.fh_arm`.

Wire-format: user programs and HDF5/Tango blobs use literal `"chN"` strings
(`pioner.shared.channels.channel_key`); internal Python references go through
the named constants above.

---

## 2. The three experiment modes

| Mode       | Heating rate     | DC profile | AC modulation | Demodulation                | AO ScanOption | AI ScanOption | Use case                                  |
|------------|------------------|------------|---------------|-----------------------------|---------------|---------------|-------------------------------------------|
| `FastHeat` | up to >1000 K/s  | ramps      | no            | none                        | `BLOCKIO`     | `DEFAULTIO` (single-shot, full buffer) | ballistic transitions, glass / melting    |
| `SlowMode` | 0.01–10 K/s      | ramps      | yes (lockin)  | per-sample time-domain      | `BLOCKIO`     | `CONTINUOUS`  | small-signal AC calorimetry on ramps      |
| `IsoMode`  | `T = const`      | constant   | optional      | per-sample lock-in **+ FFT** harmonics 1f/2f/3f when AC on | DC: `a_out`; AC: `CONTINUOUS` | `CONTINUOUS` (ring buffer) | AC heat capacity at fixed T |

Why modulation in slow / iso? On microgram samples the DC signal is buried in
1/f noise of the analog front-end. Adding a small `A·sin(2πft)` on the heater
drive produces an AC temperature response whose amplitude/phase encode the
heat capacity. We recover them in software via single-frequency lock-in
(`scipy.signal.sosfiltfilt` Butterworth LP, zero phase lag) and, in iso, also
via integer-cycle FFT for harmonic-resolved scalars.

**Modulation defaults** (in `src/pioner/settings/default_settings.json`,
`ExperimentSettings.Modulation`): `Frequency = 37.5 Hz`, `Amplitude = 0.1 V`,
`Offset = 0.0 V`. The 37.5 Hz default is **not seamless** in the 1-second
AO buffer at `fs = 20 kHz` (37.5 cycles → π-rad jump per CONTINUOUS wrap);
`IsoMode.arm` logs a `WARNING` quantifying the leakage. Pick `f_mod` from
`{1, 2, 4, 5, 8, 10, 16, 20, 25, 40, 50, ...}` Hz to make the buffer
seamless. See §3.7c.

**Modulation gating** (`ModulationParams.enabled` and `lockin_capable`):

* `enabled = (amplitude > 0) or (offset != 0)` — controls whether
  `apply_modulation` adds anything to the base profile and whether
  `IsoMode._build_profiles` takes the CONTINUOUS or DC-only branch.
* `lockin_capable = (amplitude > 0) and (frequency > 0)` — gates the
  lock-in / FFT post-processing in slow/iso `run()`.

---

## 3. The full AO / AI pipeline

```
┌───────────────────────────────────────────────────────────────────┐
│ 1. USER → PROGRAM                                                 │
│   {"ch1": {"time": [0, 500, 1000], "temp": [10, 100, 10]}, ...}   │
│   - keys: "chN" with N ∈ [ao_low, ao_high]                        │
│   - exactly one of "temp" (°C) or "volt" (V)                      │
│   - common duration > 0; fractional seconds OK (trimmed to fit)   │
└───────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────────────┐
│ 2. modes._validate_programs()                                     │
│   - rejects unknown channel keys                                  │
│   - rejects non-monotonic time arrays                             │
│   - duration just needs to be > 0 (fractional seconds allowed)    │
└───────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────────────┐
│ 3. modes._program_to_voltage()    (called by every mode's         │
│                                    _build_profiles, including the │
│                                    iso DC-only branch)            │
│   - linear interpolation onto the AO sample grid                  │
│     (samples_per_channel = sample_rate · seconds; iso AC: 1 s,    │
│      iso DC: 1 sample)                                            │
│   - if program is in °C: temperature_to_voltage(...)              │
│       • clamps requested T into [min_temp=0, max_temp]            │
│       • 90 000-point V grid → cumulative-max(T(V)) → searchsorted │
│       • tolerates the historical sub-zero dip near V≈0.16         │
│   - if program is raw `volt`: NO auto-clip (user may want         │
│       negative volts on the guard channel) but logs a WARNING     │
│       when |peak| > safe_voltage.                                 │
│   - SlowMode + IsoMode AC: apply_modulation adds                  │
│       offset + A·sin(2π·f·t) to the modulation_channel (default   │
│       HEATER_AO/ch1), then np.clip into [0, safe_voltage].        │
└───────────────────────────────────────────────────────────────────┘
   NOTE: the clamps above are a logged fallback. The primary guard is
   fail-loud at arm -- `modes._validate_safe_voltage` (heater temp >
   max_temp, or raw `volt` peak > safe_voltage) and
   `_assert_modulation_within_safe` (DC+AC peak > safe_voltage) raise
   `SafeVoltageError`, so the GUI blocks the launch (item 8 below).
                              │
                              ▼
┌───────────────────────────────────────────────────────────────────┐
│ 4. ScanDataGenerator.flatten()                                    │
│   AO buffer layout (interleaved):                                 │
│      [ch0_t0, ch1_t0, ..., chN_t0, ch0_t1, ch1_t1, ...]           │
│   - missing channels in [ao_low, ao_high] are zero-filled         │
└───────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────────────┐
│ 5. ExperimentManager                                              │
│   AI buffer = sample_rate samples per channel = 1 s of data;      │
│   sample_rate must be EVEN (half-buffer reshape).                 │
│                                                                   │
│   FastHeat / SlowMode → finite_scan(profiles, ai_chans, seconds): │
│     a) AI armed first (CONTINUOUS), AO armed second (BLOCKIO);    │
│        with hardware_trigger=True both pre-arm with EXTTRIGGER    │
│        and fire_software_trigger() releases them on a shared t=0. │
│        Fails fast BEFORE arming if the backend has no             │
│        software-trigger primitive (real uldaq has none).          │
│     b) _collect_finite_ai polls current_index at most every       │
│        50 ms (>=8x per half-buffer window) and copies each half   │
│        into ``chunks: list[ndarray]`` on flip; trims to           │
│        seconds·sample_rate at the end. The wait is on the         │
│        cancel event, so a Stop is still instant.                  │
│        Overrun guard: if the driver's scan count runs a           │
│        full buffer ahead of the collected count, raise            │
│        (finally zeroes AO) -- never return a silently             │
│        time-misaligned frame.                                     │
│     c) AO scan_stop, AI scan_stop, return ScanResult(df, rates).  │
│                                                                   │
│   IsoMode AC → ao_modulated(profiles) + start_ring_buffer:        │
│     a) ao_modulated arms AO with CONTINUOUS (+ EXTTRIGGER if      │
│        hardware_trigger). The AO buffer holds exactly 1 s of      │
│        samples and replays indefinitely.                          │
│     b) start_ring_buffer arms AI with CONTINUOUS (+ EXTTRIGGER if │
│        AO was triggered) and fires the trigger; spawns a daemon   │
│        ``AiRingBuffer`` thread that flips half-buffers into a     │
│        bounded deque (default ring_buffer_seconds = 10 s, so up   │
│        to 20 half-second chunks). Raises if the scan never        │
│        reports RUNNING within AI_SCAN_START_TIMEOUT_S (100 ms).   │
│        start_ring_buffer returns the driver's ACTUAL AI           │
│        rate (ring_ai_rate); a worker crash / driver stop          │
│        flips ring_alive() False (providers report the             │
│        stream down); overruns log ERROR + a counter.              │
│     c) snapshot_ring_buffer() returns np.concatenate(deque).      │
│                                                                   │
│   IsoMode DC → ao_set(channel, V) + start_ring_buffer:            │
│     a) ao_set is an immediate a_out (NOT a scan); AI is armed     │
│        with plain CONTINUOUS (no trigger needed: nothing on AO    │
│        to synchronise with).                                      │
│                                                                   │
│   stop() teardown ordering: AO first (drop heater), AI second.    │
│   EVERY exit from an iso run -- programmed end, abort or          │
│   exception -- drives AO to 0 V first: a bare stop would leave    │
│   the DAC holding the iso setpoint. (fast/slow keep their         │
│   program's final sample; an iso setpoint is a hold, not an       │
│   operator-chosen terminal value.) The open-ended hold lives in   │
│   start_iso_hold, not here.                                       │
└───────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────────────┐
│ 6. modes.apply_calibration()  raw → engineering units             │
│                                                                   │
│   time      = arange(N) * 1000 / sample_rate                  [ms]│
│                                                                   │
│   Taux      = AD595 correct(100 · mean(U_AI3))                [°C]│
│              # TODO(physical): replace mean() by per-sample.      │
│                                                                   │
│   Utpl_mV  = U_AI4 · 1000 / Gain_Utpl                  [mV]       │
│   temp     = Ttpl_poly(Utpl_mV + utpl0) + Taux        [°C]        │
│                                                                   │
│   Umod_mV  = U_AI1 · 1000 / Gain_Umod                  [mV]       │
│   temp-hr  = Ttpl_poly(Umod_mV + utpl0)               [°C]        │
│                                                                   │
│   Ihtr     = ihtr0 + ihtr1 · U_AI0                  [V px]        │
│   Rhtr     = (U_AI5 − U_AI0 + uhtr0) · uhtr1 / Ihtr  [V/V]        │
│       (production ihtr0=0, ihtr1=1 -> Ihtr=U_AI0 in V; Rhtr V/V)  │
│   Thtr     = Thtr_poly(Rhtr + thtrcorr)               [°C]        │
│            (NaN where |Ihtr| <= ih_idle_floor — heater idle)      │
│                                                                   │
│   Uref     = AO ch1 voltage profile (heater command)  [V]         │
│            (tiled to AI length for iso/CONTINUOUS AO)             │
└───────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────────────┐
│ 7. SlowMode / IsoMode demodulation                                │
│                                                                   │
│ 7a. Time-domain lock-in (scipy.signal.sosfiltfilt) -- both modes  │
│    in_phase(t)   = signal · sin(ωt)                               │
│    quadrature(t) = signal · cos(ωt)                               │
│    LP both with 4th-order Butterworth, Wn = (f / 5) / (fs/2)      │
│    amp(t)        = 2 · sqrt(in_phase_lp² + quadrature_lp²)        │
│    phase(t)      = −arctan2(quadrature_lp, in_phase_lp)           │
│        # positive phase = signal lags the AO reference            │
│    Output columns: temp-hr_amp, temp-hr_phase                     │
│                                                                   │
│ 7b. FFT demodulation (IsoMode only)  -- shared.modulation.        │
│     fft_demodulate                                                │
│    Iso is stationary, so a single global (A, phi) is the natural  │
│    physical observable. We pick the largest sub-window of length  │
│    N <= len(signal) such that N · f / fs is an integer (Fraction- │
│    based; for f=37.5 Hz at fs=20 kHz this picks N=19200, i.e.     │
│    36 cycles). Inside that window the rectangular FFT has zero    │
│    spectral leakage at the harmonic bins and we read              │
│        A_h   = 2 · |X[h·k_f]| / N                                 │
│        phi_h = -π/2 - arg(X[h·k_f]) + h·ω·t_start                 │
│    where t_start = (len-N)/fs (we use the trailing slice to skip  │
│    any thermal startup transient; the +h·ω·t_start term shifts    │
│    the phase reference back to sample 0 of the original input,    │
│    so FFT and time-domain lock-in agree on stationary inputs).    │
│    Harmonics 1f / 2f / 3f are extracted at no extra cost; 2f and  │
│    3f are useful in AC calorimetry as a check on heater linear-   │
│    ity. Output: df.attrs['temp-hr_fft'] = {h: {amplitude, phase}} │
│    plus df.attrs['temp-hr_fft_leakage'] (fraction of AC power not │
│    at the requested harmonics).                                   │
│                                                                   │
│ 7c. AO modulation buffer integrity check (IsoMode only) --        │
│     shared.modulation.check_ao_period_integrity                   │
│    IsoMode replays the AO buffer CONTINUOUS, so unless the buffer │
│    covers an integer number of AC cycles every wrap injects a     │
│    phase jump of 2π·(cycles - round(cycles)) rad. The check       │
│    quantifies cycles_drift, phase_jump_rad, and the resulting     │
│    spectral leakage; logs a WARNING at IsoMode.arm() when         │
│    seamless=False. Fix in production: choose f_mod so that        │
│    n·f_mod/fs is integer (e.g. at fs=20 kHz, pick f from          │
│    {1, 2, 4, 5, 8, 10, 16, 20, 25, 40, 50, ...} Hz; the historic  │
│    37.5 Hz default is *not* in this set and produces a π-rad      │
│    jump per wrap).                                                │
└───────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────────────┐
│ 8. Persistence (modes.save_run_to_h5)                             │
│    Called by Tango ``run`` after every mode finishes (skipped     │
│    when the mode returns None / empty, e.g. legacy iso-do_ai      │
│    holds-only). Output: HDF5 file at ``EXP_DATA_FILE_REL_PATH``   │
│    (= ``./data/exp_data.h5``):                                    │
│      data/{time, Taux, Thtr, Uref, temp, temp-hr, [..._amp,phase]}│
│      voltage_profiles/{ch0..chN}                                  │
│      temp_volt_programs/{chN}/{time, temp|volt}  (single-element  │
│        time/value arrays for the iso shorthand                    │
│        ``{"chN": {"volt": v}}`` form)                             │
│      calibration   (json string blob from ``Calibration.get_str``)│
│      settings      (json string blob from ``BackSettings.get_str``)│
│    Legacy facades ``back/fastheat.py`` and ``back/slow_mode.py``  │
│    still write the same shape directly via h5py for backwards     │
│    compatibility; new code paths use ``save_run_to_h5``.          │
└───────────────────────────────────────────────────────────────────┘
```

**Streaming persistence (slow off-ring, P1-17 step 4).** Fast and iso assemble
the frame in RAM and call ``save_run_to_h5`` as above (bounded: fast is
single-shot, iso is short). **Slow streams to disk instead** so a multi-hour run
never holds the full record in RAM: ``back.acquisition.DiskRecorder`` appends raw
AI (U, ADC volts) straight to ``data/exp_data_raw.h5`` as it drains the ring,
then ``modes.finalize_raw_to_h5`` reads that back **block-by-block**, calibrates
each block (per-sample; ``Taux`` from a streaming first pass; lock-in on the 1-D
``temp-hr`` column) and writes the same ``exp_data.h5`` layout. The same shape is
produced either way. ``DeviceController.run()`` returns a ``RunResult`` (paths +
summary, never an in-RAM frame); the GUI plots it via
``modes.read_calibrated_h5`` (decimated stride / ``max_points``). See
``docs/live-streaming.md`` and the P1-17 plan in ``TODO.md``.

### Half-buffer reading (no point loss)

The AI buffer is exactly `sample_rate` samples per channel = 1 s of data. We
read it via the half-buffer flip protocol that real DMA-based DAQ APIs use:

1. AI buffer is laid out flat: `n_chans × sample_rate` floats.
2. The driver fills it cyclically and exposes `current_index` (flat-buffer
   units) via `get_scan_status()`.
3. The poller (at most every 50 ms, i.e. >=8 observations per half-buffer
   window; it waits on the cancel event) tracks `last_index`. When
   `current_index` crosses the half-buffer boundary upwards, the **lower half**
   is now stable and we copy it. When `current_index` wraps back (idx <
   last_index, last was in the upper half) the **upper half** is stable and we
   copy it.
4. Each chunk is a `(half_per_channel, n_chans)` numpy view, copied into the
   `chunks` list. Total `O(seconds × sample_rate × n_chans × 8)` bytes,
   trimmed at the end to exactly `seconds × sample_rate` samples.

`half_buf_len` is computed as `half_per_channel × n_chans`, **not**
`len(buf) // 2` — so the channel-alignment of the flat buffer never depends
on whether `samples_per_channel` and `n_chans` happen to share a common
factor.

`samples_per_channel = sample_rate` must be **even**: the upper-half slice
has `samples_per_channel - half_per_channel` rows, which equals
`half_per_channel` only when even. Both `_collect_finite_ai` and
`start_ring_buffer` raise `ValueError` on odd rates; the Tango command
`set_sample_scan_rate` rejects them up-front (`int` in
`[2, MAX_SCAN_SAMPLE_RATE = 1_000_000]`, even).

This is symmetric in `_collect_finite_ai` (paced finite scan) and `_ring_loop`
(continuous iso mode).

### AO/AI synchronisation

Both scans share the same DAQ board's onboard pacer, so the relative drift
between them is bounded by clock jitter (negligible on the timescale of any
realistic scan). Per-mode arming order is documented in §3 step 5 above; the
trigger contract is the same for all CONTINUOUS-AO modes (slow/iso AC) and
for finite scans (fast).

Two start modes are supported:

* **Sequential start (default, ``BackSettings.daq_params.hardware_trigger
  = False``).** Each mode arms its scans in the order described in §3
  step 5. The two ``scan()`` calls are separated by ~100 µs of Python and
  one USB round-trip; AI typically contains a few "pre-AO" samples on
  the leading edge. For fast mode (>1000 K/s) the leading edge is
  therefore offset by 1–2 samples.
* **Hardware trigger (``hardware_trigger = True``).** All paced scans
  pre-arm with ``ScanOption.EXTTRIGGER`` and stay idle until
  ``DaqDeviceHandler.fire_software_trigger()`` pulses the trigger line.
  AO and AI then start on the same DAQ clock edge — no skew. This
  applies to:
   - ``finite_scan`` (FastHeat / SlowMode): trigger fired after AI **and**
     AO are armed.
   - ``ao_modulated`` + ``start_ring_buffer`` (IsoMode AC): AI inherits
     the trigger flag from the active AO scan; trigger fired by
     ``start_ring_buffer`` once AI is armed.
   - DC iso (``ao_set`` + ``start_ring_buffer``): AO is not a scan, so AI
     is armed plain CONTINUOUS regardless of ``hardware_trigger``.
  The mock implements EXTTRIGGER as a shared ``threading.Event`` plus a
  single ``time.monotonic()`` reference for both workers; this path is
  exercised by ``test_fast_mode_with_hardware_trigger_runs_clean`` and
  ``test_iso_ac_with_hardware_trigger_runs_clean``. Real-hardware
  loopback validation (1 kHz square wave on AO ch1 → AI ch1, leading
  edge ≤ 1 sample) is still pending — see ``TODO.md`` P0-5.

---

## 4. Calibration

The `Calibration` dataclass (`pioner.shared.calibration`) holds two groups of
parameters:

* **Chip-specific** (per sensor): `Theater`, `Ttpl`, `Thtr`, `Thtrd`, `Uhtr`,
  `Ihtr`, `Amplitude correction`, `R heater`, `R guard`, `Heater safe voltage`.
  Produced by the calibration procedure, live next to each chip.
* **Hardware-side** (electronics): `Gain Utpl`, `Gain Umod`,
  `AD595 low correction`. These are properties of the *signal-conditioning
  board*, not of the chip; they live in the `Hardware` block of the
  calibration JSON (defaults `11.0`, `121.0`, and the historical
  AD595 < −12 °C polynomial `[2.6843, 1.2709, 0.0042867, 3.4944e-05]`).

### Coefficient units (load-bearing)

Identifiers and unit conventions used by `apply_calibration`:

| Coefficient   | Symbol in code   | Unit / convention                                       |
|---------------|------------------|---------------------------------------------------------|
| `Utpl.0`      | `utpl0`          | mV (added to the `gain`-corrected thermopile voltage)   |
| `Ttpl.{0,1}`  | `ttpl0, ttpl1`   | °C/mV, °C/mV² (polynomial in `Utpl + utpl0`)            |
| `Uhtr.{0,1}`  | `uhtr0, uhtr1`   | V, dimensionless (`(U_AI5 − U_AI0 + uhtr0) · uhtr1`)    |
| `Ihtr.{0,1}`  | `ihtr0, ihtr1`   | `ih = ihtr0 + ihtr1·U_AI0`; production (and defaults) `ihtr0=0, ihtr1=1`, so `ih = U_AI0` in **V** — a current proxy, NOT amperes (AI ch0 is not a calibrated shunt; SI calibration is future, P2-21) |
| `Thtr.{0,1,2,corr}` | `thtr0..2, thtrcorr` | polynomial in `Rhtr + thtrcorr`; `Rhtr` is **dimensionless** (V/V) under the production identity (ohms only under a future SI calibration). Production `(-1069.7, 0.78336, -8.67e-5)` |
| `Theater.{0,1,2}`  | `theater0..2`   | °C/V, °C/V², °C/V³ (cubic in `V_heater_drive`); production `(-2.425, 8.04, -0.43)` |
| `R heater`    | `rhtr`           | Ω (metadata, not used in formulas — informational)      |
| `Heater safe voltage` | `safe_voltage` | V; clamps temp programs and AC modulation peak       |

Default-constructed `Calibration` is the **identity** (`utpl0=0`,
`ttpl0=ihtr1=uhtr1=theater0=...=1`), used as a unit-test fallback. The
temperature polynomials need real production coefficients, but for `Ihtr` the
identity (`ihtr0=0, ihtr1=1`) **is** the production value: `ih = U_AI0` is an
intentional voltage proxy, so `Rhtr = (U_AI5 - U_AI0 + uhtr0)·uhtr1 / Ihtr` is
dimensionless (V/V) and you cannot back out physical amperes/ohms (P0-3). The
regression `tests/test_apply_calibration.py
::test_rhtr_units_are_ohms_with_si_calibration` exercises a
*hypothetical* SI calibration (`ihtr1 = 1/R_shunt`), not the production
identity — see `TODO.md` P2-21.

### Temperature → voltage inversion

`temperature_to_voltage` (in `pioner.shared.utils`) inverts the cubic
`Theater` polynomial numerically: 90 000-point V grid over
`[0, safe_voltage]`, `np.maximum.accumulate(T(V))` to monotonise, then
`np.searchsorted(temp_mono, temp_clipped)`. Catastrophic non-monotonicity
(`T(V_max) ≤ T(0)`) is rejected with `ValueError`; the small sub-zero dip
the historical 39392 polynomial has near `V ≈ 0.16 V` is tolerated by the
cumulative-max. Output is the grid voltage directly (no early rounding); the
grid step (`resolution`, 0.1 mV default) is already below the 16-bit DAC LSB
(~0.305 mV), so resolution is DAC-bound on real hardware.

---

## 5. Mock backend

`pioner.back.mock_uldaq` ships a pure-Python simulator that is auto-selected
when the real `uldaq` cannot be imported (libuldaq missing on macOS, etc.).
Selection is silent (no env-var, no flag) — see `DAQ_AVAILABLE` in the same
module. Key contract guarantees:

* `create_float_buffer(...)` returns a Python list (real uldaq returns a
  ctypes float array). Both shapes accept slice assignment.
* `a_in_scan` does not copy the buffer. The mock spawns a daemon thread that
  mutates the very list passed in so callers can poll progress.
* `current_index` and `current_scan_count` advance with wall-clock time.
* When an AO scan is active, AI samples are derived from `voltage_at(ch, t)`
  + deterministic ~0.5 mV noise term. **This is not a thermal model of
  the chip** — only enough to exercise the post-processing pipeline. The
  noise term is `math.sin(t·1234.5 + channel)·0.5e-3`, a coherent ~196 Hz
  tone visible in any FFT. Avoid choosing `f_mod` near 196 Hz when running
  iso/slow tests on the mock (TODO.md P1-15).
* `scan_stop` joins the worker before returning, so re-arming a new scan is
  race-free.
* `EXTTRIGGER` is implemented as `_SharedScanState.trigger_event` +
  `trigger_t0`: AO and AI workers block on the same event and read the same
  monotonic time at fire. This is the authoritative simulation of the
  hardware-trigger path.
* The mock does **not** enforce the analog range — the
  `_RANGE_MAX_VOLTAGE` guard in `AoDeviceHandler` does, and matches the
  way real uldaq saturates / errors. Tests assume that guard catches
  out-of-range values in both `set_voltage` and `scan` paths.

`debug.py` is the smoke-test entry point:

```bash
PYTHONPATH=src .venv/bin/python -m pioner.back.debug
```

---

## 6. Tango layer

`pioner.back.nanocontrol_tango.NanoControl` is a single-device server.

Commands:

| Command                        | Args                     | Description                                                |
|--------------------------------|--------------------------|------------------------------------------------------------|
| `set_connection`               | —                        | discovery + connect to USB-DAQ                             |
| `disconnect`                   | —                        | release the DAQ                                            |
| `apply_default_calibration`    | —                        | reload `default_calibration.json`                          |
| `apply_calibration`            | —                        | reload `calibration.json`                                  |
| `load_calibration`             | `str` (json blob)        | overwrite `calibration.json` from outside                  |
| `set_sample_scan_rate`         | `int`                    | change AI/AO rate; rejects non-even or out-of-range values |
| `reset_sample_scan_rate`       | —                        | re-parse rate from `BackSettings`                          |
| `select_mode`                  | `str` (`fast/slow/iso`)  | choose the next mode to arm                                |
| `arm`                          | `str` (json programs)    | build voltage profiles, ready to run; stash programs in `_last_programs` for the post-run HDF5 dump |
| `run`                          | —                        | execute the armed mode (blocks for finite scans, returns   |
|                                |                          | when iso reaches `duration_seconds` or `stop_run` fires);  |
|                                |                          | on success calls `save_run_to_h5(...)` → `EXP_DATA_FILE_REL_PATH` (= `./data/exp_data.h5`) for the GUI to download |
| `stop_run`                     | —                        | request abort of the running mode (iso `stop()`)           |
| `arm_fast_heat`/`run_fast_heat`| (legacy)                 | shortcuts that pre-select fast                             |
| `arm_iso_mode`/`run_iso_mode`  | (legacy)                 | shortcuts that pre-select iso                              |

Pipes (Tango read-only attributes):

| Pipe                           | Returns                                                                |
|--------------------------------|------------------------------------------------------------------------|
| `get_info`                     | static dev/contact/model metadata                                      |
| `get_current_calibration`      | `Calibration.get_str()` JSON                                           |
| `get_sample_rate`              | `{"sr": ai_params.sample_rate}`                                        |

PyTango is *optional*: importing `nanocontrol_tango` without PyTango installed
falls through to a no-op decorator stack so unit tests can still import the
module.

---

## 7. Front-end (Qt5 / silx)

`pioner.front.mainWindow` is the live experiment GUI. It is a thin Tango
client; all heavy lifting (validation, AO/AI, demodulation, persistence)
happens in the back-end. PyTango is dynamically imported only when the user
toggles "no hardware" off; if the import fails the GUI drops into a
no-hardware mode with the experiment widgets still interactive (so the
operator can edit programs, plot existing HDF5 files, and save settings).

What the GUI currently exposes:

* **Connection panel** — `set_connection` / `disconnect` Tango calls (ON is
  refused / disabled while connected; a connect whose setup fails is
  disconnected again instead of orphaned); data
  path (read-only field; every GUI run writes a new
  `<DataPath>/pioner_<timestamp>_<mode>.h5` via `mainWindow._next_data_path`,
  never overwriting) and calibration path inputs (`select_data_path`,
  `select_calibration_file`). New paths are stored as `./`-relative when
  they live under `cwd` so `settings.json` stays portable across machines
  (`mainWindow._relative_if_under_cwd`).
* **Calibration panel** — view (`calibWindow`), apply (`apply_calib` →
  `device.load_calibration` + `device.apply_calibration`), reset to default
  (`apply_default_calib`). This panel and the sample-rate / modulation / data
  path controls are locked while a run or an eternal hold is active
  (`mainWindow._refuse_while_busy` backs the disabled buttons for dialog and
  programmatic paths).
* **Sample-rate panel** — Apply sets the selected mode's rate on the back-end
  (`controller.override_mode_rate`, which rejects odd, sub-Nyquist or
  over-budget rates) and saves it to `settings.json` (`FrontSettings.
  set_mode_sample_rate`); Reset reverts an unapplied edit to the saved rate
  (also on the back-end).
* **Modulation params editor** (`apply_modulation_params` /
  `reset_modulation_params`) — three line edits for `Frequency` (Hz),
  `Amplitude` (V), `Offset` (V). Apply validates and applies the values on
  the running local back-end first (`DeviceController.set_modulation`:
  finite, >= 0, lock-in Nyquist for every mode rate, peak within
  `safe_voltage`; all-or-nothing), then updates `FrontSettings`, saves
  `settings.json` and discards any armed program. The legacy Tango backend has
  no such command (`NotImplementedError` -> error pop-up). Reset restores the
  fields from the applied values. Units in the UI are V (the historical "mA"
  labels were a leftover misprint, fixed in `mainWindowUi.py`).
* **Fast-mode profile editor** (`fh_arm` / `fh_run`) — a `time × value`
  table; `experimentTimeComboBox` selects ms/s, `experimentTempComboBox`
  selects Temperature (°C, sent as `temp`) or Voltage (V, sent as `volt`).
  `fh_arm` rejects an empty / all-zero program with an `ErrorWindow`
  (instead of silently sending a degenerate profile). `fh_run` (Start) runs
  only while the program armed from the editor belongs to the selected mode
  (`mainWindow._armed_mode`); a mode change, any program edit, a rate or
  calibration change, or an iso Set discards it. The compiled
  `time_temp_volt_tables` includes `ch0=0.1 V` (shunt-bias), `ch1=heater`
  (DC ramp from the table), `ch2=2.5 V trigger gate dropping to 0 at the
  end`. `fh_run` triggers `device.run_fast_heat`, downloads
  `raw_data.h5` and `exp_data.h5` over HTTP from `settings.http_host`,
  and plots `temp` via silx.
* **Iso "Set / Off" pair** — `set_temp_volt` arms iso on `HEATER_AO`
  (`pioner.shared.channels.HEATER_AO = "ch1"`) with the chosen unit and
  runs it; `unset_temp_volt` calls `controller.heater_off()` (`zero_ao`: stops
  the AO scan, AC modulation included, and drives every AO channel to 0 V), or
  `stop_run()` while a timed iso run is in flight. It no longer re-arms a
  `volt=0` iso setpoint (with modulation configured that kept a clipped
  half-sine on the heater). Both calls guard against a missing backend and pop
  an `ErrorWindow` instead of crashing. The System box adds an always-visible
  **HEATER OFF** button (same action, any mode) and a **Heater** state
  indicator (`UNCONFIRMED` instead of `OFF` whenever `heater_off()` returned
  False; the base / Tango fallback always does -- it can only issue the
  device-side `stop_run`); `mainWindow._update_controls` derives every launch/stop button's
  enable state from the session (run in flight / eternal hold lock the mode
  combo, Arm and Start).
* **Result viewer** (`resultsDataWidget`) — silx multi-curve plot built
  from the run's result file, read back decimated to `Results.MaxPlotPoints`
  (`/data/...` group keys map 1:1 to curves; `temp` is visible by default,
  others toggled). `mainWindow._on_run_finished` reports every outcome: a
  failure (error pop-up with the back-end message and the heater state), an
  abort (partial data + path), a run that did not start, and the saved file in
  the status bar.

**Slow mode is NOT yet exposed in the GUI**: the user can only run fast or
iso. Wiring slow mode requires a `select_mode("slow")` button and the
existing profile editor (see §8 item 3). The Tango layer is ready.

Settings paths (`CalibrationPath`, `DataPath`, `SampleRate`,
`Modulation`, `Tango/HttpHost`) are read by `FrontSettings` only — the
back-end ignores them (see `BackSettings` docstring). On `closeEvent`
the GUI first stops everything (`disconnect`: abort run / end hold, AO to
0 V, release the DAQ; confirmation while the heater is busy), then writes
everything back to `./settings/settings.json`.

---

## 8. Outstanding work / global TODOs

The authoritative, prioritised list is in `TODO.md`. The items below summarise
what is still open after the 2026-05-09 audit (all listed bugs in TODO.md
sections P0/P1 that are not yet closed). None block the 3-mode pipeline from
working end-to-end on mock or on real hardware.

### Global / architectural

1. **Sub-second program durations — DONE.** The `program_duration % 1 s == 0`
   constraint has been lifted: the AI buffer stays one second and
   `finite_scan` collects whole half-buffer chunks then trims to
   `round(sample_rate * seconds)`, so fractional-second durations work.
   (`experiment_manager._collect_finite_ai`, `modes._validate_programs`.)
2. **Hardware trigger — real-hardware validation** — `EXTTRIGGER` is
   implemented for `finite_scan` (FastHeat / SlowMode), `ao_modulated`
   (IsoMode AC) and `start_ring_buffer`. Mock-tested in
   `test_fast_mode_with_hardware_trigger_runs_clean` and
   `test_iso_ac_with_hardware_trigger_runs_clean`. The loopback test on a
   real DAQ board (1 kHz square wave on AO ch1 → AI ch1, leading edge
   ≤ 1 sample) is still pending — `TODO.md` P0-5.
3. **Slow mode in the GUI** — add a mode dropdown and reuse the existing
   profile editor. Backend (`select_mode("slow")`, `arm`, `run`) is already
   plumbed.

### Physical fidelity

4. **`Ihtr` is a voltage proxy, not amperes** (settled with the physicist,
   `TODO.md` P0-3). Production calibration (and the bundled defaults) use
   `ihtr0 = 0, ihtr1 = 1`, so `ih = U_AI0` in **volts** — AI ch0 is the node
   after the series sense resistor, not a calibrated shunt. `Rhtr = U/ih` is
   therefore dimensionless (V/V) and the `Thtr` polynomial absorbs the scaling.
   A proper SI calibration (`ihtr1 ~ 1/R_shunt`, `ih` in amperes, `Rhtr` in
   ohms) is future work — `TODO.md` P2-21 (the `Rhtr`-units regression
   `test_rhtr_units_are_ohms_with_si_calibration` exercises that
   hypothetical SI path, not the production identity).
5. **AD595 Taux is averaged over the whole scan** — replace `df[3].mean()`
   in `apply_calibration` by either a per-sample correction or a
   low-pass-filtered trace. Drift over long slow ramps (>30 s) is
   O(0.5 °C) on lab-temperature changes. There is also a stub TODO at the
   same call site asking to expose an FFT spectrum of AI ch3 as a 50/60 Hz
   mains-pickup diagnostic.
6. **Temperature-to-voltage monotonicity** — when committing a new chip
   `Theater` polynomial, verify `dT/dV > 0` everywhere on
   `[0, safe_voltage]`. The current production polynomial
   `(-2.425, 8.04, -0.43)` has a tiny dip we tolerate via cumulative-max,
   but coefficient drift can widen it.
7. **AC bandwidth vs ramp rate (slow mode)** — the lock-in default
   `bandwidth = f / 5 = 7.5 Hz` corresponds to a settling time
   `~0.13 s`. For ramp rates above ~5 K/s the bandwidth starts smearing the
   `C_p(T)` curve. Make `bandwidth` an explicit `ModulationParams` field.
8. **Over-safe-voltage is fail-loud at arm (P1-4).** A heater program
   (temperature above the chip ceiling `max_temp = T(safe_voltage)`, raw `volt`
   peak, or modulated `DC+AC` peak above `safe_voltage`) is **rejected at
   `arm`** (`modes._validate_safe_voltage` / `_assert_modulation_within_safe`
   raise `SafeVoltageError`), so the GUI blocks Start + pops up rather than
   silently clamping. The clamps stay as a **logged** last-resort fallback:
   `temperature_to_voltage` logs when it caps an out-of-range temperature, and
   `_clip_modulation_to_safe` logs the out-of-range sample count (e.g.
   `DC=7 V, A=2 V, safe=8 V` flat-topping the sine). Both are never silent.
9. **AO buffer seamlessness at f_mod = 37.5 Hz** — `IsoMode.arm` logs a
   warning quantifying the defect, but the production fix (drop to a
   seamless `f_mod` such as 40 Hz, or expose the buffer length as a
   setting) is `TODO.md` P0-4.
10. **Mock realism** — the mock copies AO voltage to AI ch5, scales it to
    put a small thermopile signal on ch1/ch4, and exposes ~25 °C on ch3. It
    does not simulate the chip's RC thermal response, so testing `C_p`
    reconstruction algorithms against the mock is not meaningful. Also
    injects a coherent ~196 Hz tone (TODO.md P1-15).

### Code-quality

11. **Wildcard import `from pioner.shared.constants import *`** in
    `settings.py` and `front/mainWindow.py` makes refactors brittle.
    Replace by explicit imports.
12. **`mainWindow.fh_arm` profile cleanup** — empty / all-zero programs
    are now rejected with an `ErrorWindow`, but
    `correctedProfile = uncorrectedProfile[:, :np.argmax(uncorrectedProfile[0])+1]`
    still silently truncates a program at the first row whose time equals
    the maximum (so two equal max-time rows drop the second one). Should
    raise on a non-monotonic time column instead.

### Recently closed (2026-05-09 / 2026-05-10 audits)

* Rhtr unit error (mΩ vs Ω in `apply_calibration`) — corrected.
* IsoMode DC-only bypass of calibration / `safe_voltage` — fixed.
* `AoDeviceHandler.set_voltage` / `.scan` now reject voltages outside the
  configured analog range.
* `ExperimentManager.stop()` now stops AO before AI.
* Default `Modulation.Offset` now `0.0 V` (was a hidden 0.3 V DC bias).
* `_collect_finite_ai` rejects odd `sample_rate` instead of crashing in
  `np.reshape`.
* `Tango.set_sample_scan_rate` validates the integer (positive, even,
  ≤ `MAX_SCAN_SAMPLE_RATE`).
* `hardware_trigger` now applied to iso/slow CONTINUOUS paths
  (`ao_modulated` + `start_ring_buffer`), not only `finite_scan`.
* `modes.save_run_to_h5` unifies the legacy HDF5 export across all three
  modes; `Tango.run` calls it after every successful run, so iso also
  ends up on disk (was previously fast/slow only via the legacy facades).
* `mainWindow.fh_arm` rejects empty / all-zero program tables explicitly.
* GUI modulation labels say `V`, not `mA` (display-only fix).
* `set_temp_volt` / `unset_temp_volt` / `fh_run` guard `self.device is None`.
* GUI no-hardware mode keeps the experiment widgets enabled so programs
  can still be edited and HDF5 results plotted offline.
* GUI writes `CalibrationPath` / `DataPath` as `./`-relative when they
  sit under `cwd`, so `settings.json` stays portable.
* `mainWindow.HEATER_CHANNEL_KEY` now reuses the named constant
  `pioner.shared.channels.HEATER_AO` instead of the literal `"ch1"`.

---

## 9. Test matrix

| Test file                    | Coverage                                                                                                                                  |
|------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------|
| `test_calibration.py`        | identity, clamping, vectorised round-trip, error paths, production polynomial inverts                                                     |
| `test_modulation.py`         | `apply_modulation`, lock-in amp/phase, FFT demod (1f/2f/3f, aliasing, leakage), AO period integrity (seamless / 37.5 Hz defect / aliased) |
| `test_mock_uldaq.py`         | lifecycle, shared buffer, scan progression, race-free re-arm                                                                              |
| `test_modes_e2e.py`          | fast / slow / iso end-to-end on mock; temp-program path; validation errors; iso DC temp goes through calibration (regression for #2);    |
|                              | `ao_set` rejects out-of-range voltages (regression for #5); iso AC honours `hardware_trigger` (regression for #3); iso `stop()` early    |
| `test_apply_calibration.py`  | `Uref` tiling for iso, `Thtr` NaN-when-idle, raw-column drop, empty-input, **Rhtr units in Ω with production calibration** (regression for #1) |

```bash
PYTHONPATH=src .venv/bin/pytest tests/              # full suite ~55 s (count: docs/tests-info.md)
PYTHONPATH=src .venv/bin/python -m pioner.back.debug   # smoke test all 3 modes
```

The mock-specific tests are skipped when a real `uldaq` driver is detected
(no env-var needed; the dispatcher checks `DAQ_AVAILABLE` at import time).

---

## 10. Key physics formulas (reference card)

All formulas below are what `apply_calibration` and the mode classes
actually compute, with units pinned. Identifiers match the code.

### Heater drive — temperature → voltage (FastHeat / SlowMode / IsoMode)

```
V_drive(t) = T_to_V_inv(T_user(t))      [V, in [0, safe_voltage]]

V_drive_AC(t) = clip(V_drive(t) + offset + A·sin(2π·f·t),
                     0, safe_voltage)   [V, slow / iso AC]
```

`T_to_V_inv` numerically inverts the cubic `T(V) = θ0·V + θ1·V² + θ2·V³`
on a 90 000-point grid (`pioner.shared.utils.temperature_to_voltage`).
`A = ModulationParams.amplitude`, `offset = ModulationParams.offset`,
`f = ModulationParams.frequency`.

### Engineering units (apply_calibration)

```
Taux       = AD595_correct(100 · mean(U_AI3))                        [°C]

Utpl_mV    = U_AI4 · 1000 / Gain_Utpl                                [mV]
T          = ttpl0·(Utpl_mV + utpl0) + ttpl1·(Utpl_mV + utpl0)² + Taux   [°C]

Umod_mV    = U_AI1 · 1000 / Gain_Umod                                [mV]
T_hr       = ttpl0·(Umod_mV + utpl0) + ttpl1·(Umod_mV + utpl0)²      [°C]

Ihtr       = ihtr0 + ihtr1·U_AI0    (production ihtr0=0, ihtr1=1)    [V proxy]
Rhtr       = (U_AI5 - U_AI0 + uhtr0)·uhtr1 / Ihtr                    [V/V]
Thtr       = thtr0 + thtr1·(Rhtr + thtrcorr) + thtr2·(Rhtr + thtrcorr)²  [°C]
              (NaN where |Ihtr| <= ih_idle_floor — heater idle;
               `Ihtr idle floor` in the calibration JSON, default 5e-4 V
               in the proxy domain — above ADC noise, bench-tunable)
```

`U_AI{0,1,3,4,5}` are raw AI samples in **volts**. `Gain_Utpl=11`,
`Gain_Umod=121` from the `Hardware` calibration block. Production (and the
bundled defaults) use `ihtr0=0, ihtr1=1`, so `Ihtr = U_AI0` is a voltage proxy
(not amperes) and `Rhtr` is dimensionless — see §8 item 4 / `TODO.md` P2-21.

### Lock-in (time-domain, `lockin_demodulate`)

```
in_phase(t)   = signal(t) · sin(2π·f·t)
quadrature(t) = signal(t) · cos(2π·f·t)
{I_lp, Q_lp}  = sosfiltfilt(Butter4, Wn=(f/5)/(fs/2), {in_phase, quadrature})
amp(t)        = 2·sqrt(I_lp² + Q_lp²)                       [same units as signal]
phase(t)      = -arctan2(Q_lp, I_lp)                        [rad in (-π, π]; +ve = lag]
```

Default `bandwidth = f / 5`, settling time ≈ `5/(2π·bandwidth) ≈ 0.13 s`
at `f = 37.5 Hz` (see todo item 7).

### FFT demodulation (iso AC, `fft_demodulate`)

For a stationary signal sampled at `fs` over an integer-cycle slice of length
`N`:

```
X = rfft(signal[start:])                                    # N samples
A_h    = 2 · |X[h·k_f]| / N                                 [units of signal]
phi_h  = wrap(-π/2 - arg(X[h·k_f]) + h·ω·t_start)           [rad in (-π, π]]
leakage = 1 - Σ_h |X[h·k_f]|² / Σ_k |X[k]|²                 [dimensionless]
```

with `k_f = N·f/fs` (integer by construction), `ω = 2π·f`,
`t_start = (len(signal) − N) / fs` so the recovered phase is referenced to
sample 0 of the original input. Harmonics 1f / 2f / 3f extracted at no
extra cost; aliased harmonics (`h·f ≥ fs/2`) return `NaN`.

### AO buffer integrity (CONTINUOUS replay, `check_ao_period_integrity`)

```
cycles          = N · f / fs
cycles_drift    = cycles - round(cycles)                   [cycles]
phase_jump_rad  = 2π · cycles_drift                        [rad per wrap]
seamless        = (|phase_jump_rad| < 1e-3) and not aliased
```

At the default `f_mod = 37.5 Hz`, `fs = 20 kHz`, `N = 20 000`:
`cycles = 37.5`, `phase_jump_rad ≈ ±π` ⇒ NOT seamless. `IsoMode.arm`
logs a warning with `cycles_drift`, `phase_jump_rad`, and FFT leakage.

### Heat capacity (sketch, not implemented in pipeline)

For reference — what the demodulated AC observables encode:

```
P_AC     = V_AC · I_AC · cos(phi_drive)                     [W]
C_p(T)   ~ P_AC / (ω · ΔT_AC) · cos(phi_response)           [J/K]
```

`P_AC` from heater drive (slow ramp T-axis), `ΔT_AC` from `temp-hr_amp`,
`phi_response` from `temp-hr_phase`. Production C_p reduction lives outside
this back-end (downstream analysis code).
