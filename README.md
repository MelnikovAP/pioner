# PIONER Lab

> Platform for Integrated Operative Nano Experiments and Research (former *Nanocal*).

PIONER drives MCC USB-DAQ boards to perform single-chip nanocalorimetry on
microgram samples. The codebase covers three experimental modes — *fast*,
*slow*, *iso* — and a Qt5 GUI / Tango server for remote control.

---

## 1. Hardware overview

* **DAQ board:** MCC **USB-2637** (USB-2600 series, 16-bit, 1 MS/s,
  64 single-ended AI channels, 4 AO channels at +/-10 V), driven via the
  [`uldaq` Python bindings](https://files.digilent.com/manuals/UL-Linux/python/index.html).
  Datasheet: [specs/USB-2637.pdf](specs/USB-2637.pdf). The board uses
  single-ended inputs only; there is no differential mode. AI and AO
  scan pacers are independent (no shared internal clock), so synchronous
  AO+AI start is achieved via the external trigger (TTLTRG), not via a
  common pacer.
* **Wiring (default channel layout):**

  | Direction | Channel | Purpose                                                       |
  |-----------|---------|---------------------------------------------------------------|
  | AO ch0    | 0       | Sample current shunt drive / monitoring bias                  |
  | AO ch1    | 1       | Heater voltage (the temperature program & AC modulation live here) |
  | AO ch2    | 2       | Trigger / gate output                                         |
  | AO ch3    | 3       | Reserved (guard heater)                                       |
  | AI ch0    | 0       | Heater current (voltage proxy; not a calibrated shunt, see P0-3) |
  | AI ch1    | 1       | Umod — high-gain modulation read-back (gain ≈ 121)            |
  | AI ch3    | 3       | AD595 ambient / cold-junction reference (100 °C/V)            |
  | AI ch4    | 4       | Utpl — standard thermopile (gain ≈ 11)                        |
  | AI ch5    | 5       | Heater voltage feedback                                       |

  Hardware gains and the AD595 correction polynomial are calibrated values;
  see *Calibration* below.

---

## 2. Installation

### 2.1 Quick start (development on macOS / Linux)

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip wheel
pip install -e .[dev]            # core deps + pytest
pip install -e .[gui]            # adds silx + pyqt5
pip install -e .[server]         # adds pytango (Linux + Raspberry Pi)
pip install -e .[hardware]       # adds uldaq python bindings
```

`uldaq` will install on macOS but `import uldaq` raises `OSError` because
`libuldaq.dylib` is not packaged. On any host where the library is missing,
`pioner.back.mock_uldaq` automatically substitutes a pure-Python simulator
(see [Mock backend](#5-mock-daq-backend)).

Launch the single-window GUI (all three modes + live streaming):

```bash
python -m pioner.runUI --mock        # in-process LocalDeviceController (mock DAQ)
python -m pioner.runUI --hardware    # legacy Tango network backend
python -m pioner.runUI               # autodetect (no PyTango -> mock/local)
```

### 2.2 Raspberry Pi (back-end only, no GUI)

The front-end (Qt) and back-end (DAQ + Tango) are intentionally split via
optional-dependency groups. Install only what each host needs:

| Host | Command | Gets |
|------|---------|------|
| **Raspberry Pi** (instrument) | `pip install -e .[hardware,server]` | uldaq + pytango, no Qt |
| **Laptop / workstation** (GUI) | `pip install -e .[gui,server]` | pyqt5 + silx + pytango, no uldaq |
| **Dev machine** (all + tests) | `pip install -e .[hardware,gui,server,dev]` | everything |

`pyqt5` / `silx` are never pulled in on the Pi with this install. The
`src/pioner/front/` source directory is present on disk (it comes with
`git clone`) but nothing imports it unless `runUI.py` is invoked explicitly —
which will fail with `ImportError` on the Pi, as expected.

**System packages (Pi, one-time).**
Build `libuldaq` from source before `pip install -e .[hardware]`:

```bash
sudo apt install gcc g++ make libusb-1.0-0-dev
wget https://github.com/mccdaq/uldaq/releases/download/v1.2.1/libuldaq-1.2.1.tar.bz2
tar -xvjf libuldaq-1.2.1.tar.bz2
cd libuldaq-1.2.1 && ./configure && make && sudo make install
```

After that, clone the repo on the Pi and install:

```bash
git clone <repo-url> pioner
cd pioner
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip wheel
pip install -e .[hardware,server]
```

Verify DAQ is visible (USB-2637 must be connected and powered):

```bash
python -c "import uldaq; print(uldaq.get_daq_device_inventory(uldaq.InterfaceType.USB))"
```

Run the back-end smoke check (no hardware needed, uses mock):

```bash
python -m pioner.back.debug
```

For the first end-to-end run against a real USB-2637 board, follow the
operator checklist in [docs/hardware-bringup.md](docs/hardware-bringup.md)
(required settings, real-vs-mock status readout, and the P0-5 trigger
loopback). Each live-board step is a HARD STOP.

### 2.3 Compatibility notes

* Python 3.11 is the supported target. 3.10 and 3.12 also build.
* `uldaq` 1.2.3 (Nov-2021) is the latest upstream release; it ships wheels
  for cp36–cp311. On Python 3.12+, building from source may be required.
* `pytango ≥ 10` ships precompiled wheels for Linux/macOS; building from
  source is rarely necessary.

---

## 3. Three calorimetry modes

For µg samples on a thin-film chip the heat capacity signal is tiny: in pure
DC heating the AC noise of the front-end masks the signal entirely. We
therefore run two distinct families of experiment:

| Mode | Heating rate | Modulation | Signal extracted | Implementation |
|------|--------------|------------|------------------|----------------|
| **fast** | > 1000 K/s (ballistic) | none | direct T(t), enthalpy from area | `pioner.back.modes.FastHeat` |
| **slow** | 0.01 – 10 K/s | AC sine on heater | C_p(T) via lock-in | `pioner.back.modes.SlowMode` |
| **iso**  | constant T   | AC sine on heater | C_p(T) at one point | `pioner.back.modes.IsoMode` |

The AC modulation (default 37.5 Hz / 0.1 V from `settings/settings.json`)
puts a small sine wave on top of the slow heater profile. A software lock-in
detector at the modulation frequency recovers the AC temperature amplitude
`ΔT_AC` and the phase lag `φ`. Heat capacity is then

```
C_p(T) ∝ P_AC / (ω · ΔT_AC) · cos φ
```

The lock-in is implemented as a 4th-order Butterworth low-pass applied with
`scipy.signal.sosfiltfilt` (zero phase lag). See `pioner.shared.modulation`.

### 3.1 Picking a mode programmatically

```python
from pioner.back.modes import create_mode
from pioner.back.daq_device import DaqDeviceHandler
from pioner.shared.calibration import Calibration
from pioner.shared.settings import BackSettings
from pioner.shared.constants import DEFAULT_SETTINGS_FILE_REL_PATH

settings = BackSettings(DEFAULT_SETTINGS_FILE_REL_PATH)
calibration = Calibration()
calibration.read("./settings/calibration.json")

with DaqDeviceHandler(settings.daq_params) as daq:
    daq.try_connect()

    programs = {
        "ch0": {"time": [0, 1000], "volt": [0.1, 0.1]},
        "ch1": {"time": [0, 250, 750, 1000], "temp": [0, 200, 200, 0]},
        "ch2": {"time": [0, 1000], "volt": [5, 5]},
    }
    mode = create_mode("fast", daq, settings, calibration, programs)
    mode.arm()
    df = mode.run()  # pandas.DataFrame with engineering-unit columns
```

### 3.2 Program format

Each AO channel program is a dict with:

* `"time"` — list of monotone time points starting at 0 (in **milliseconds**).
* exactly one of `"temp"` (in °C, calibration is applied) or `"volt"` (in V).

The total duration may be any positive value (fractional seconds are allowed):
the AI frame is collected against a one-second buffer and trimmed to
`round(sample_rate * total_s)`. See `pioner.back.modes._validate_programs`.

For the iso mode, the shorthand `{"chN": {"volt": v}}` is also accepted and
gets normalised internally.

---

## 4. AO/AI pipeline

```
                          ┌────────────────────────────┐
   user program (per AO   │ pioner.back.modes.BaseMode │
   channel: time + temp  ─►  validate                  │
   or volt)               │  interpolate onto AO grid  │
                          │  T → V via Calibration     │
                          │  (slow/iso) AC modulation  │
                          └────────────┬───────────────┘
                                       │ voltage_profiles dict
                          ┌────────────▼───────────────┐
                          │ ScanDataGenerator          │
                          │  flatten to interleaved    │
                          │  AO buffer                 │
                          └────────────┬───────────────┘
                                       │
                                       │
              ┌────────────────────────▼─────────────────────────┐
              │ ExperimentManager                                │
              │  ┌───────────┐         ┌────────────┐            │
              │  │AoDevice   │         │AiDevice    │ buffer     │
              │  │ a_out_scan│ paced   │ a_in_scan  │ shared     │
              │  │ BLOCKIO/  │         │ CONTINUOUS │ via DMA    │
              │  │ CONT.     │         │            │            │
              │  └───────────┘         └────────────┘            │
              │       │                       │                  │
              │  finite_scan: collect 0.5s    │                  │
              │  half-buffer chunks until     │                  │
              │  N samples = rate * seconds   │                  │
              │  (no point loss, no double    │                  │
              │  reads)                       │                  │
              │                               │                  │
              │  iso (ring buffer): bg thread │                  │
              │  appends chunks to deque,     │                  │
              │  trim to ring_buffer_seconds  │                  │
              └────────────────┬──────────────┘                  │
                               │ pandas.DataFrame (raw counts)   │
                               │                                 │
                  ┌────────────▼───────────────┐                 │
                  │ apply_calibration          │                 │
                  │  Taux from AD595 (ch3)     │                 │
                  │  T from Utpl  (ch4)        │                 │
                  │  T-hr from Umod (ch1)      │                 │
                  │  Thtr from V/I (ch5,ch0)   │                 │
                  └────────────┬───────────────┘                 │
                               │                                 │
                               │ engineering units +             │
                               │ Uref (AO ch1 trace)             │
                               │                                 │
                  ┌────────────▼───────────────┐                 │
                  │ Lock-in (slow/iso only)    │                 │
                  │  IQ demod @ f_mod          │                 │
                  │  Butterworth LP 0-phase    │                 │
                  │  amp + phase               │                 │
                  └────────────┬───────────────┘                 │
                               │                                 │
                  ┌────────────▼───────────────┐                 │
                  │ HDF5 (legacy compat)       │ for FastHeat    │
                  │ data/exp_data.h5           │ / SlowMode      │
                  └────────────────────────────┘                 │
                                                                 │
                  GUI plots the run file (read back decimated) ──┘
```

Buffer-side details:

* The AI buffer is **exactly one second long** (`samples_per_channel =
  sample_rate`). Both halves are filled by the driver in turn; the reader
  detects the half-flip via `current_index` and copies whichever half has
  just become stable. This gives 0.5 s of jitter tolerance for the polling
  thread. **Integrity is checked against the driver's scan count**: if the
  host stalls longer than the buffer depth and a half is overwritten unread,
  a finite scan **aborts fail-loud** (AO zeroed) instead of returning a
  silently time-misaligned frame; the persistent ring logs an ERROR and
  counts the gap (`_ring_overrun_samples`).
* The driver-reported **actual** AI rate (which can deviate slightly from the
  requested rate on real hardware) is what feeds the time axis, calibration,
  and lock-in: `finite_scan` returns it in `ScanResult.ai_rate`, and the
  persistent ring exposes it as `ExperimentManager.ring_ai_rate` /
  `DeviceController.ai_sample_rate`. The off-ring slow path uses the ring rate
  as well, so both slow paths agree on the time axis.
* A crashed or driver-stopped ring worker is **visible**: the providers gate
  `is_streaming()` / `peek` / `read_new` on the worker thread being alive, so
  a dead stream reads as down instead of serving stale ring data forever.
* Starting the ring **confirms the scan actually reached `RUNNING`** (polled
  for up to `AI_SCAN_START_TIMEOUT_S` = 100 ms) and raises otherwise: a driver
  that accepted the request but never started would leave the worker spinning
  on an empty buffer behind a "live" stream.
* The flip-detection loops wait on a **cancel/stop event**, not `sleep`, so a
  Stop is honoured immediately even though the finite loop now polls at most
  every 50 ms (>= 8 observations per half-buffer window) instead of every
  millisecond. The ring worker deliberately keeps the 1 ms poll -- see
  `TODO.md` P1-45.
* Both AO and AI scans are stopped explicitly via `scan_stop`. The mock
  backend exposes a `threading.Event`-based stop so the iso ring-buffer
  thread joins cleanly within ~10 ms.
* `_prime_pandas` warms up `to_hdf` once at process start so the first scan
  doesn't lose ~1 second of data to the lazy initialisation of PyTables.

### Constraints & invariants (load-bearing)

These hold across the back-end; breaking one usually produces numbers that
*look* right but aren't (see CLAUDE.md for the full list):

* **AI buffer = exactly one second** (`samples_per_channel = sample_rate`).
  This is the fixed unit the slow/iso half-buffer flip works on. Program
  **duration may be fractional** now (the whole-second `total_ms % 1000 == 0`
  rule was lifted) -- `finite_scan` trims the collected frame to
  `round(sample_rate * seconds)` -- but the buffer itself stays 1 s.
* **Fast-heat uses a single-shot `DEFAULTIO` full-buffer scan** (read once at
  the end, no FIFO overrun); **slow/iso use the `CONTINUOUS` 1 s half-flip**.
* **Sample rate must be even** for the half-flip reshape (the persistent ring
  and slow/iso all use it); the fast single-shot path does not strictly need
  it, but the active rate also feeds the ring, so even is required throughout.
* **Sample rate is per-mode.** `Scan.SampleRate` in `settings.json` is a map
  `{Default, Fast, Slow, Iso}` (default 2 kHz monitor, fast 20 kHz, slow/iso
  2 kHz); a bare int still works (same rate for all). Arming a mode applies its
  rate; the GUI's single rate field shows the selected mode's rate and an
  **Apply** press confirms it (arming is blocked until then), applies it to the
  back-end and saves it to `settings.json`; **Reset** reverts an unapplied edit
  to the saved rate. A run or hold
  always plays at the rate its program was **armed** with
  (`LocalDeviceController._restore_armed_rate`): the AO profile length is
  computed for that rate, so e.g. a repeat fast run switches back to 20 kHz
  after the previous run restored the monitor rate (replaying it at 2 kHz would
  time-scale the whole program). Odd,
  sub-Nyquist (`rate <= 2*f_mod`), or over-budget rates are rejected: the
  USB-2637 hardware-paced ceiling of 1,000 kS/s is **aggregate across all
  scanned channels** (one muxed ADC; User's Guide ch. 4, specs/USB-2637.pdf
  p. 14), so `rate x n_AI_channels` must fit `MAX_SCAN_SAMPLE_RATE`.
* **AO and AI MUST share one sample rate / clock domain** -- they are always
  set equal; the pipeline assumes a single clock, so an AO != AI rate is a bug,
  not a supported configuration. Any rate change sets both at once.
* **Lock-in needs `f_mod < sample_rate / 2`**; iso replays a 1 s AO buffer
  CONTINUOUS, so `f_mod` should give an integer number of cycles per second to
  avoid a phase jump at the wrap (37.5 Hz does not -- a known WARNING).
* **Safe-voltage block (fail-loud)**: a program -- temperature, raw `volt`, or
  AC modulation peak -- that would drive the heater past `safe_voltage` is
  **rejected at arm** (Start stays disabled + a pop-up; the operator fixes the
  program). The `[0, safe_voltage]` clamp stays as a **logged** last-resort
  fallback for any path that bypasses arm validation, never silent.
  (`safe_voltage` is a conservative 8 V by default; the real ceiling is
  chip-specific -- see the chip config plan, todo P1-42.) The heater is also
  driven to **0 V on Off / disconnect / abort -- including an error mid-run**
  (`zero_ao`; `finite_scan` and the streaming run zero AO on a cancel, an
  operator Stop or an exception) so it is never left latched (the DAC holds its
  last sample). A fast/slow run that reaches its programmed end deliberately
  keeps the final sample on the DAC at the back-end level -- the ramp table owns
  the terminal value; the **GUI** then drives 0 V right after the run unless
  **"hold final value"** is ticked (the heater indicator then shows
  `FINAL VALUE` until Off / disconnect). The GUI also drives 0 V on connect, so
  a DAC left latched by a crashed session is not reported as `OFF`.
  An **iso run always ends at 0 V**, its programmed end included: an iso
  program's terminal value *is* the hold setpoint, so keeping it would leave the
  chip powered after a run the operator considers finished. The open-ended hold
  is the separate `start_iso_hold` path, ended by Off (`heater_off`: stops the
  AO scan, AC modulation included, and drives every AO channel to 0 V) or
  `stop_run` (which zeroes too).
* **`Thtr` is NaN at idle** (heater current ~ 0) rather than a divide-by-zero
  sentinel; `Uref` is tiled to the AI length for CONTINUOUS / iso.
* **Start order is AI then AO** so the AO leading edge is not missed (without a
  hardware trigger there is a small ~100 us start skew -- todo P0-5). Enabling
  `DAQ.HardwareTrigger` on a backend without a software-trigger primitive
  (real uldaq has none) **fails fast at scan setup**, before any scan is
  armed, instead of gating both scans on a trigger that can never fire.
* **AO buffers are size-capped at arm**: the interleaved AO buffer is built in
  RAM in full (no AO streaming), so fast/slow programs whose buffer would
  exceed `AO_BUFFER_MAX_BYTES` (512 MiB) are rejected fail-loud (warning above
  64 MiB). Iso is exempt -- its AO buffer is at most one second.

---

## 5. Mock DAQ backend

`pioner.back.mock_uldaq` is a drop-in replacement for `uldaq`. It is used
automatically when the real driver is missing.

* Same class hierarchy: `DaqDevice`, `AiDevice`, `AoDevice`, `Range`,
  `ScanOption`, …
* Buffer is **not** copied: the mock's worker thread mutates the very list
  passed to `a_in_scan` so existing callers that read the buffer in-place
  continue to work.
* `current_scan_count` and `current_index` advance with wall-clock time so
  the half-buffer reader actually flips.
* AI samples are synthesised from the latest AO voltage on the same channel
  (small additive deterministic noise). Channel layout matches the real
  hardware (see *Calibration*).
* No security theatre, no rate limiting, no session tokens. `disconnect`,
  `release`, `reset` are simple state changes.

This makes development on macOS realistic enough to exercise the entire AO
→ AI → calibration → lock-in pipeline; the test suite under `tests/` does
exactly that.

---

## 6. Calibration

Two calibration JSON files back the front-end (mirroring the
`default_settings.json` / `settings.json` split):

* `default_calibration.json` — identity calibration (V == V, T == T), shipped
  with the package under `src/pioner/settings/` (the fallback).
* `calibration.json` — chip-specific coefficients (filled in via the GUI); the
  runtime copy under `settings/` in the working directory.

Beyond the historical `Theater`/`Thtr`/`Ttpl` polynomials, the calibration
JSON now carries an explicit **Hardware** sub-block describing the analog
front-end:

```json
"Hardware": {
  "Gain Utpl": 11.0,
  "Gain Umod": 121.0,
  "AD595 low correction": [2.6843, 1.2709, 0.0042867, 3.4944e-05]
}
```

These were previously hard-coded inside `_apply_calibration`. The block is
optional — falling back to the historical defaults when absent.

### Round trip (T ⇄ V)

`pioner.shared.utils.temperature_to_voltage` is fully vectorised
(`np.searchsorted`) and tolerates small sub-zero dips of the heater
polynomial near `V = 0` (production sensors have one); only catastrophic
non-monotonicity (overall decreasing trend) is rejected.

---

## 7. Tango server

```bash
python -m pioner.back.nanocontrol_tango NanoControl
```

Public commands:

| Command            | Description                                   |
|--------------------|-----------------------------------------------|
| `set_connection`   | Open the USB connection to the DAQ board      |
| `disconnect`       | Release the DAQ board                         |
| `apply_default_calibration` / `apply_calibration` | Load calibration from disk |
| `select_mode("fast"/"slow"/"iso")` | Pick the mode for the next arm/run |
| `arm(programs_json)` | Validate + build profiles for the selected mode |
| `run`              | Execute the armed mode                        |
| `arm_fast_heat`, `run_fast_heat`, `arm_iso_mode`, `run_iso_mode` | Legacy shortcuts |

---

## 8. Tests

```bash
PYTHONPATH=src .venv/bin/pytest tests/ -v
```

The suite covers calibration round-trip, T↔V vectorised conversion,
modulation/lock-in (including FFT integer-cycle window and AO period
integrity), the mock DAQ contract, the post-processing edge cases
in `apply_calibration` (Uref tiling, Thtr-NaN, Rhtr units regression),
and an end-to-end pass through all three modes on the mock backend
including the hardware-trigger path. It also pins the default-calibration
identity constants (`tests/test_calibration.py`, todo P2-21) and round-trips
the settings-driven `HardwareTrigger` flag (`tests/test_back_settings.py`).
The full suite runs in **~55 seconds** locally; see
[docs/tests-info.md](docs/tests-info.md) for the canonical test count and a
numbered per-test index.

---

## 9. Outstanding work / known limitations

* **AO/AI start skew.** By default the two scans are armed sequentially
  (AI first, then AO, so no leading AO edge is missed) with a few ms
  between starts; for the 1000+ K/s fast mode the leading 1-2 ms of the
  trace is therefore not perfectly aligned. A hardware-trigger path exists
  (`DaqParams.hardware_trigger`, default off): both scans pre-arm with
  `ScanOption.EXTTRIGGER` and a single `fire_software_trigger` releases
  them on a shared t=0. It is now settings-driven -- set
  `DAQ.HardwareTrigger: true` in `settings.json` to enable it without a code
  edit. **Mock-only for now**: real uldaq has no software-trigger primitive
  (releasing the scans would need a DIO pulse into the trigger input, not yet
  implemented), so enabling the flag on real hardware fails fast at scan
  setup instead of hanging two gated scans (todo P0-5, see
  [docs/hardware-bringup.md](docs/hardware-bringup.md)).
* **GUI mode selection (fast / slow / iso).** The main window has a
  `Mode` combo: fast and slow share the ramp-table editor (slow layers AC
  modulation in the backend), iso uses the Set/Off controls. The GUI talks
  to the instrument through a `DeviceController` (`arm(mode_name, ...)` /
  `run()`), not the legacy `arm_fast_heat` Tango command. **Iso "Set" holds
  the setpoint indefinitely** (non-blocking; `start_iso_hold`) until "Off"
  (which drives every AO channel to a true 0 V via `heater_off`, stopping the
  AC modulation too), or — with a duration in the iso panel — runs a timed program that
  auto-returns the heater to 0 V after N seconds. Only an **empty** duration
  means an endless hold; `0`, negative, sub-millisecond or non-numeric values
  are rejected. A **Heater** indicator in the
  System box always shows the drive state (`OFF` / `RUN` / `HOLD` /
  `FINAL VALUE`, red while powered; `UNCONFIRMED`, also red, after any
  heater-off -- connect, Off, HEATER OFF, end of run -- that could not confirm
  0 V on every AO channel, never a false `OFF`; the legacy Tango backend can
  only stop the device-side run, so it always reports unconfirmed), and the
  **HEATER OFF** button below it
  (enabled whenever connected, in every mode) aborts any run or hold and drives
  every AO channel to 0 V. While an eternal hold is active the mode combo, Arm
  and Start are locked (end the hold first). **Closing the window** stops
  everything first -- aborts any run / hold, drives AO to 0 V and releases the
  DAQ -- and asks for confirmation (default Cancel) while the heater is under
  program control. **ON** (and the backend checkbox) is disabled while
  connected -- a second connect would orphan the live controller -- and a
  connect whose setup fails releases the half-open device. **Start** is
  enabled only after a successful **Arm** in the currently selected mode, and
  any change of mode, program, sample rate or calibration (or an iso Set)
  discards the armed program -- Start always runs exactly what the editor
  shows (`controller.run()` itself would replay whatever was armed last).
  While a run or an eternal hold is active the **Experiment** box (data path,
  calibration, sample rate, modulation), Arm and the settings Load / Reset are
  locked -- also when reached through the calibration / settings dialogs; a
  hold still allows re-Set and R-corr auto-zero. **Run outcomes are always
  reported**: a failed run pops the back-end error together with the heater
  state, an aborted run says it saved partial data and where, a run that did
  not start says so, and every run's result file is named in the status bar
  (full path in its tooltip). The **Modulation** block's Apply validates on the
  back-end first (finite, >= 0, lock-in Nyquist for every mode rate, `offset +
  amplitude` within `safe_voltage`), then applies it to the running back-end
  (`DeviceController.set_modulation`), saves it to `settings.json` and discards
  any armed program; connect pushes the GUI's modulation too. Iso and slow stream live
  against the persistent ring buffer (off-ring, no pause); only fast still
  pauses the live stream for its sub-second run (off-ring for fast is blocked
  on real-hardware sample-alignment validation, see `docs/live-streaming.md`).
  A dedicated CalibrationMode is not yet a run mode (todo P1-22).
* **Mock data is not a thermal model.** The synthetic AI signal mirrors the
  AO voltage scaled by hand-picked constants. It is sufficient for
  pipeline shape validation, not for closed-loop control development.
* **`Thtr` is NaN whenever the heater-current proxy is at or below the
  calibration idle floor** (`Ihtr idle floor`, default 0.5 mV in the volts
  proxy domain — just above the mock's synthetic noise; bench-tune per rig).
  Below the floor `Rhtr = U/ih` would be noise-over-noise. Earlier versions
  emitted a sentinel of around –1070 °C in those samples. If you re-process
  old HDF5 files, drop the rows with `np.isfinite(Thtr)` first.
* **`Uref` reflects the actual commanded voltage**: for iso (CONTINUOUS
  AO) the per-second AO buffer is tiled to match the AI length, so the
  column is meaningful for the full duration of an iso run.

---

## 10. Project layout & open-source separation

```
src/pioner/
  back/    DAQ + acquisition + experiment modes (talks to uldaq / mock)
  front/   Qt single-window GUI (optional; only loaded by runUI)
  shared/  calibration, channels, modulation, settings, constants
settings/  runtime config + calibration JSON (settings.json, calibration.json, ...)
data/      HDF5 working files (see "Data files" below)
specs/     MCC board datasheets (USB-2637 etc.)
docs/      reference library + Sphinx site (docs/source/)
postmortem/  resolved-incident write-ups (indexed by ERRORS.md)
```

**Front-end config.** The GUI reads `settings/ui_settings.json` from the
working directory if present, else the bundled
`src/pioner/settings/default_ui_settings.json` (parsed by
`shared/settings.UISettings`; absent keys fall back to built-in defaults).
Besides the scope/plot layout (`Plot`, `Sliders`), it holds the GUI's
operational values, each validated (an invalid value logs a warning and uses
the default):

* `Run.StopJoinTimeoutSeconds` (default 3) -- how long Disconnect / window
  close wait for an aborted run to finish before the backend is torn down.
* `Data.FileNameTemplate` (default `pioner_{timestamp}_{mode}.h5`; must be a
  plain `.h5` name using `{timestamp}` -- required -- and optionally `{mode}`)
  and `Data.TimestampFormat` (default `%Y-%m-%d_%H-%M-%S`; no path
  separators) -- the per-run result file name (see "Data files").
* `Results.MaxPlotPoints` (default 5000) -- how many points the Result tab
  reads back (decimated) from a run file.
* `Ring.MaxSeconds` (default 4) -- depth of the live AI ring the GUI's
  back-end is built with (`LocalDeviceController(ring_max_seconds=...)`); it
  bounds the scope history and the disk recorder's drain slack.

Deliberately **not** in this file: the auxiliary AO drive levels a ramp
program carries (ch0 0.1 V bias, ch2 2.5 V trigger gate, `mainWindow.
_arm_with_tables`) -- hardware drive values without documented safe bounds
stay in code rather than in an operator-editable file.

The back-end is deliberately instrument-agnostic where it can be: the DAQ
device handling, the mock backend, channel/range/sample-rate configuration,
and the acquisition/streaming layer do not depend on any nanocalorimeter
specifics. There is an active plan to split these into a reusable open-source
DAQ library, leaving the chip-specific calibration / modes / lock-in as the
proprietary layer — see **[pioner-pypi.md](pioner-pypi.md)** for the verified
boundary and migration plan.

## 11. Data files

**GUI runs** write one new file per run into the chosen **Data path**
(`DataPath` in `settings.json`; the field is read-only, set with the browse
button): `pioner_<timestamp>_<mode>.h5` by default (front-end config
`Data.FileNameTemplate` / `Data.TimestampFormat`), plus a `<name>_raw.h5`
sibling for streaming (slow / timed-iso) runs. A run **never overwrites** an
earlier result: a name collision gets a `_1`, `_2`, ... suffix. An unusable
data folder blocks Start with an error. `DeviceController.run(cal_path)`
returns a `RunResult` (file paths + summary, **not** an in-RAM frame); the GUI
reads the file back **decimated** for the plot (`modes.read_calibrated_h5`), so
a long run never loads wholly into memory.

`data/` additionally holds HDF5 working files written by non-GUI callers (not
reference fixtures):

* `data/exp_data.h5` — the result in **engineering units (T)** when
  `run()` is called **without** a path (scripts, tests, the Tango download path,
  the legacy facades): overwritten by every such run.
* `data/exp_data_raw.h5` — its **raw AI (U, ADC volts)** sibling, streamed
  straight to disk by the `DiskRecorder` during a slow / timed-iso off-ring
  run, then calibrated by `modes.finalize_raw_to_h5` (chunked, flat memory).
  Kept for re-calibration.
* `data/raw_data.h5` (+ `data/raw_data/`) — raw AI buffer dumps from the
  acquisition layer.

These are runtime artefacts; a path-less `run()` overwrites `exp_data.h5` (and
`exp_data_raw.h5`), so restore them from git if you clobbered a reference scan.

## 12. Documentation map

* **[README.md](README.md)** — this file: current state, how to run.
* **[TODO.md](TODO.md)** — forward-looking roadmap (back / front / hardware /
  open-source split).
* **[ERRORS.md](ERRORS.md)** + `postmortem/` — resolved incidents, chronological.
* **[pioner-pypi.md](pioner-pypi.md)** — open-source / proprietary split plan.
* **[docs/tests-info.md](docs/tests-info.md)** — canonical test count + numbered
  per-test index (the single place the count lives).
* **docs/** — reference library: [docs/pipeline.md](docs/pipeline.md) (full
  AO/AI pipeline spec), [docs/mock-verification.md](docs/mock-verification.md),
  [docs/design-notes.md](docs/design-notes.md),
  [docs/hardware-bringup.md](docs/hardware-bringup.md),
  [docs/modulation.md](docs/modulation.md),
  [docs/live-streaming.md](docs/live-streaming.md),
  [docs/Martin-calibration-procedure.md](docs/Martin-calibration-procedure.md),
  and the Sphinx API site under `docs/source/` (built to `docs/build/`).

## License

See [LICENSE](LICENSE).
