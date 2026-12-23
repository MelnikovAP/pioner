# PIONER — TODO / roadmap

Single forward-looking backlog for the whole project: back-end, front-end,
hardware bring-up, and cross-cutting work. Each item is self-contained: what to
do, where, why, and how to verify. **P0** items go first, **P3** is polish.
Current state (what already works) lives in [README.md](README.md); resolved
incidents live in [ERRORS.md](ERRORS.md) + `postmortem/`.

Sections below: **P0** critical correctness, **P1** architectural/feature work
(incl. hardware bring-up, front-end, closed-loop control, and the
open-source/proprietary split — see [pioner-pypi.md](pioner-pypi.md)), **P2**
code quality, **P3** docs.

File references use the `path/to/file.py:line` format. Test command:
`PYTHONPATH=src .venv/bin/pytest -q`.

## Status

- `pytest tests/`: **full suite passes** (mock backend, ~80 s; canonical count +
  per-test index in `docs/tests-info.md`).
- `python -m pioner.back.debug` runs all three modes end-to-end clean.
- Mock-DAQ pipeline verification: see `docs/mock-verification.md` — modulation
  + lock-in confirmed within ~10 % of the analytical amplitude, no sample
  loss, `Uref` tiled correctly for finite / CONTINUOUS / DC-iso paths.
- All "won't run" bugs are closed; remaining work is architectural rough
  edges and physical fidelity items for real hardware.
- Pipeline reference: `docs/pipeline.md`. Manual mock usage: `docs/mock-verification.md`.

**Conventions kept on purpose:** column name `Uref` (not `Uheater`).
Heater channel `"ch1"` is now the named constant `HEATER_AO` in
`pioner.shared.channels` (see that module for the full layout); the wire
format remains `"ch{N}"`. (The `total_ms % 1000 == 0` whole-second constraint
has been lifted -- fractional-second durations are now allowed.)

---

## P0 — critical correctness bugs (open)

### P0-3. `apply_calibration`: Ihtr calibration is intentionally dimensionless

**Where:** `src/pioner/back/modes.py` (`apply_calibration`)

**Status (confirmed with physicist 2026-06-01):**
Production calibration files use `ihtr0 = 0, ihtr1 = 1`. This is intentional:
`ih = V_ch0` (volts, not amperes). AI ch0 is the node after the series resistor
before the amplifier loop — it is a voltage proportional to heater current, not
a shunt voltage with a known R_shunt. The `Thtr` polynomial is fitted against
this voltage-proxy directly, so `Rhtr = V_heater / ih` is dimensionless
(V/V), and the polynomial coefficients absorb the implicit scaling. The circuit
does NOT use a separate shunt resistor measurable by AI ch0. The comment in
modes.py claiming `ihtr1 = 1/R_shunt ≈ 5.88e-4` is wrong — it has been
corrected.

**Open (low priority):** a proper physical calibration in SI units (ih in
amperes, Rhtr in ohms) would require knowing the transfer function of the
amplifier loop on ch0. If that becomes available, add a note to the calibration
wizard and adjust the polynomial fitting accordingly.

### P0-4. IsoMode AO buffer is not seamless at the production f_mod = 37.5 Hz

**Where:** `src/pioner/back/modes.py` (`IsoMode._build_profiles`) and
`settings/settings.json` (default `Modulation.Frequency = 37.5`).

**What:** the iso AO buffer is sized to exactly 1 second (`n = sample_rate
= 20000`). With `f_mod = 37.5 Hz` that is `37.5` cycles in the buffer ->
the CONTINUOUS replay re-emits sample 0 with a phase offset of
`pi rad` (half a period), producing a square-wave-like edge at every
1 s wrap. In practice it is quasi-seamless (a few periods of glitch at
each wrap), not a hard discontinuity — confirmed with the physicist 2026-06-01.

`shared.modulation.check_ao_period_integrity` now logs a WARNING at
`IsoMode.arm()` quantifying the defect. The warning is the diagnostic;
the production fix is one of:

1. Drop `f_mod` to a value such that `n * f_mod / sample_rate` is an
   integer. At `fs = 20 kHz`, `n = 20000`, the eligible set is
   `f in {1, 2, 4, 5, 8, 10, 16, 20, 25, 40, 50, ...}` Hz. `40 Hz` is
   the closest to the historical 37.5 Hz; the C_p calibration may need
   to be re-checked.
2. Or size the AO buffer to the smallest integer-cycle multiple at
   37.5 Hz (= 1600 samples = 80 ms; LCM of 1600 and `n` ≤ rate is 19200
   samples = 0.96 s) by exposing the AO buffer length as a setting.

**Priority: low** (quasi-seamless is acceptable for current measurements).

**Physicist answer (2026-06-04):** keep `f_mod = 37.5 Hz` as-is for now. It is
changeable later, but the open question is *why exactly 37.5 Hz* historically
(provenance to be recovered). The one hard constraint when it is eventually
retuned: **avoid mains frequencies (50 / 60 Hz)** and their harmonics so the
lock-in does not sit on line pickup. No code change now; revisit when the
provenance is known and a bench re-check of C_p is scheduled.

### P0-5. AO/AI start skew — no trigger on rig; software offset-trim if needed

**Where:** `src/pioner/back/experiment_manager.py` (`finite_scan`),
`src/pioner/back/daq_device.py` (`DaqParams.hardware_trigger`,
`fire_software_trigger`).

**Status:** the trigger primitive is implemented **in the mock backend only**
and mock-tested (see
`tests/test_modes_e2e.py::test_fast_mode_with_hardware_trigger_runs_clean`).
Both AO and AI pre-arm with `ScanOption.EXTTRIGGER` when
`BackSettings.daq_params.hardware_trigger=True`, and a single
`fire_software_trigger` call releases them on a shared t=0. Default is
`False` so existing callers and mock tests are unaffected.

**Now config-driven (2026-06-03):** `hardware_trigger` is parsed from the
`HardwareTrigger` boolean in the `DAQ` block of `settings.json` /
`default_settings.json` (`HARDWARE_TRIGGER_FIELD` in `shared/constants.py`,
parsed in `BackSettings.parse_daq_params`). The loopback validation below can
now be turned on without a code edit — just flip `HardwareTrigger: true`.

**Confirmed with physicist 2026-06-01:** correct start order is AI first,
then AO — this matches the current code (`_start_ai_scan` is called before
`_start_ao_scan` in `finite_scan`).

**Physicist answer (2026-06-04):** the production rig has **no external
trigger line** (no DIO/jumper wired to the board trigger input). So the
`EXTTRIGGER` loopback below cannot be run as-is, and `HardwareTrigger` stays
`false` by default. If the residual AO/AI start skew turns out to matter, the
planned path is the **per-host software offset trim** (measure the persistent
skew once, store it, trim the leading N samples in `apply_calibration`) rather
than wiring a trigger.

**Note (arm/start workflow, 2026-06-05):** the absence of a hardware trigger
is what forces fast's AI-arm (begin acquisition) to live on **start**, not on
**arm**. Without a trigger an armed AI scan acquires immediately, so a human
pause between arm and start would fill fast's single-shot buffer with baseline
before the event fires. Today fast's **arm** therefore only reconfigures the AI
device to the fast rate (and pauses the live ring); **start** does AI-arm then
AO back-to-back (AI-first, ms apart). If a trigger line is ever added, AI can
prime-and-wait at **arm** and **start** just fires `fire_software_trigger`,
restoring the natural arm=prime / start=fire model and removing the leading-edge
latency window. See [docs/live-streaming.md](docs/live-streaming.md) for the
arm/start workflow design.

**Fail-fast landed (2026-09-03):** real uldaq has **no** software-trigger
primitive (`fire_software_trigger` is mock-only; releasing EXTTRIGGER-armed
scans on real hardware would need a DIO pulse into the trigger input, not
implemented). `finite_scan` / `ao_modulated` now check
`DaqDeviceHandler.supports_software_trigger()` and raise BEFORE arming, so
`HardwareTrigger: true` on a real board fails loud instead of hanging two
gated scans.

**Open:** if/when skew matters, implement the software offset-trim. (The
`EXTTRIGGER` loopback validation only applies if a trigger line is ever added.)
Drive a 1 kHz square wave on AO ch1, read it back on AI ch1, find the leading
edge; the fallback options are documented inline in `finite_scan`
(pacer-clock sharing or a per-host software offset trim).

---

## P1 — architectural / logical improvements

### P1-6. Tango: `select_mode` + `arm` state machine is not fail-loud

**Where:** `src/pioner/back/nanocontrol_tango.py:183-203`

**What:** `select_mode` stores `self._mode_name`. `arm(programs_json)`
reads it. If the user forgot `select_mode`, the previous value is reused
silently — surprising and easy to break in a multi-step session.

**Action:** introduce a single `arm(name, programs_json)` command that
takes the mode name explicitly. Keep `select_mode` + `arm(programs_json)`
as deprecated aliases that log a warning when used.

### P1-11. `BackSettings.parse_*`: mixed validation styles (immediate vs deferred)

**Where:** `src/pioner/shared/settings.py:104-243`

**Action:** unify on batched collection (helper returns `(value, ok)`,
does not raise). The user gets all problems on one line instead of one at
a time.

### P1-14. `mock_uldaq._fill_loop` is pure-Python and slow

**Where:** `src/pioner/back/mock_uldaq.py:320-353`

**What:** one `math.sin` call per sample. A 60-second scan at 20 kHz with
6 channels = 7.2 M iterations ⇒ ~3 s of CPU on the mock side, which
distorts the timing of long iso runs.

**Action:** generate `chunk_samples` with numpy in a single call
(`np.sin(omega * t_arr)` + broadcasting over channels). Slice-assign into
`buf[base:base+n_chans*chunk]`.

### P1-15. `mock_uldaq._synthesise_sample` injects a coherent ~196 Hz tone

**Where:** `src/pioner/back/mock_uldaq.py:362`

**What:** `math.sin(t * 1234.5 + channel) * 0.5e-3` is deterministic
(useful for tests) but it is also a **clean tone at ~196 Hz** with 0.5 mV
RMS. Visible in any FFT and lock-in at that frequency. Misleading when
debugging if `f_mod` is anywhere near 196 Hz.

**Action:** replace with `np.random.default_rng(seed=hash(channel))`
Gaussian noise of the same RMS. Make the seed configurable via
`PIONER_MOCK_NOISE_SEED`.

### P1-17. Live AI streaming architecture (persistent AI + dormant disk recorder)

**What:** SlowMode / IsoMode / Calibration currently block until the run
finishes. Operator wants real-time UI updates plus chip-alive monitoring
between experiments. Full design + decision log captured in
[docs/live-streaming.md](docs/live-streaming.md).

**Status: software scope complete (close-out 2026-06-10).** The persistent
AI ring, `DiskRecorder` (chunked capture + `finalize_raw_to_h5`), slow and
finite-iso off-ring streaming, interruptible run + `Stop`, non-blocking GUI
run, temperature limits, and the segment builder all landed (see `README.md`
and the design + decision log in `docs/live-streaming.md`; per-step history is
in git). The default device state is now a persistent live stream and every
recorded mode returns a `RunResult` (paths on disk, not an in-RAM frame).

**Remaining (blocked / deferred -- not doable on the mock):**
- **Fast off-ring -- blocked on hardware (P1-28).** `FastHeat` still owns a
  single-shot 20 kHz scan, so `run()` pauses the live stream for the
  sub-second fast run. Lifting it needs real-hardware validation of AO/AI
  sample alignment at >1000 K/s, which the mock cannot verify. Carry it as a
  bench item under P1-28.
- **`MonitorAO` -- closed (subsumed).** Between-experiment AC drive is already
  provided by the eternal iso hold (`start_iso_hold()`, "Set" with no
  duration: DC+AC on AO, live plot running). No separate helper planned.
- **Tango path -- deferred.** Incompatible with the persistent AI scan and
  currently disabled; `TangoDeviceController` is unverified. Repair when Tango
  becomes relevant again.
- **7b-cosmetic (optional GUI polish, deferred).** Unify iso "Set/Off" onto the
  shared Arm/Start/Stop buttons. The working Set/Off UX is kept as-is; revisit
  only if the unified lifecycle is wanted.
- **Chip-detect arm/start/stop gate -- see P1-36** (blocked on the bench
  threshold answers).

### P1-18. External trigger integration (synchrotron / Raman / diffractometer)

**What:** Multi-instrument workflow — chip sits in beam path, beamline
fires TTLTRG, PIONER captures synchronized response. Pre-trigger
baseline needed (no missed initial samples, no 500 ms gap on 1-second
fast-heat experiments).

**Action:** AO armed with `ScanOption.EXTTRIGGER`, AI persistent
(see P1-17). DiskRecorder active from Arm onward — pre-trigger baseline
captured naturally (= operator-controlled time between Arm press and
trigger fire). UI emits DIO "Ready" signal to beamline. Sample-accurate
trigger timestamping via counter input deferred until first synchrotron
run requires it. See §5 of [docs/live-streaming.md](docs/live-streaming.md).

### P1-19. Flash-chip support: additional AI channel for on-chip thermistor (Tamb)

**What:** Flash-chip variants have an on-chip thermistor wired in for
ambient-temperature sensing. Current AI channel map (6 channels:
Uref / Umod / Uhtr / Uaux / Utpl / Uhtrabs) doesn't expose this.

**Action:** Confirm pin allocation with operator. Extend
`DEFAULT_AI_CHANNELS` in `shared/channels.py`, settings schema,
`apply_calibration` to produce a `Tamb` engineering column.
Config-driven so existing 6-channel setups don't break. **TODO:** clarify
whether thermistor reads via the same Uaux/AD595 pipeline or a separate
channel.

### P1-20. Sample rate ceiling and per-segment dynamic rate

**What:** Operator has run experiments at 166 kHz stably but considers
that excessive. Suggested production ceiling: **50 kHz**. Higher rates
inflate file size linearly (50 kHz x 6 ch x 8 B = 2.4 MB/s sustained
vs current ~1 MB/s at 20 kHz). Idea: dynamic per-segment rate (fine
resolution during transient, coarse during isothermal hold) to keep
files manageable.

**Board-limit validation landed (2026-09-03):** the USB-2637 hardware ceiling
(1,000 kS/s **aggregate** across scanned channels, User's Guide ch. 4 /
specs/USB-2637.pdf p. 14) is now enforced in
`LocalDeviceController._validate_rate` and the Tango `set_sample_scan_rate`
(`rate * n_AI_channels <= MAX_SCAN_SAMPLE_RATE`). The softer *production*
ceiling below remains open.

**Action:** (a) Document a hard sample-rate ceiling — default suggestion
50 kHz, capped in settings validator. (b) Investigate dynamic
per-segment rate. **Constraint:** mid-experiment rate reconfigure
breaks the persistent-AI assumption from P1-17. Alternatives: post-run
downsampling per region, or per-segment AO programs that the recorder
metadata-tags. **Open design question, requires operator + physics
discussion.**

### P1-21. Differential calorimetry (two chips or one chip with two regions)

**What:** Standard nanocalorimetry technique: compare sample-loaded chip
against reference chip to suppress common-mode drift. Either two
physical chips on one board, or one chip with two heater regions.
Not supported in current code.

**Action:** Hardware decision first — USB-2637 has 4 AO and 64 AI SE
channels, can drive two chips on one board. Need: extension of
`ChannelProgram` to per-chip programs, differential demod step in
`apply_calibration`, UI panel for two-chip setup, possibly new mode
`DifferentialMode` orchestrating both chips' AO programs simultaneously.
**Significant scope** — multi-week feature.

### P1-22. CalibrationMode per Martin algorithm

**What:** Mainline has no calibration workflow (JSON edited manually).
Operator wants this implemented per the Martin calibration procedure
(see [docs/Martin-calibration-procedure.md](docs/Martin-calibration-procedure.md))
with optimization of the polynomial fit stages.

**Action:** Port IR-branch's `CalibrationWizard`
([pioner-IR-branch/pioner_app/ui/calibration_wizard.py](pioner-IR-branch/pioner_app/ui/calibration_wizard.py))
as the UI scaffold. Adapt the three-stage flow (Thtr / Theater / Ttpl)
to the Martin algorithm specifics. Consider numerical-optimization
improvements (constrained least squares vs unconstrained, robust fit
against melting-plateau outliers). **Depends on P1-17** (live streaming
required for the cursor-pick during ramp). See also B1-B4 in
[docs/ir-merge-answers.md](docs/ir-merge-answers.md) for
procedure details (answers received from the IR-branch dev).

### P1-23. Thermostat / atmosphere control (cryogenic + gas-controlled experiments)

**What:** Open-air room-temperature experiments are limiting. To extend
to cryogenic ranges or controlled atmospheres, PIONER would need to
integrate with an intercooler / refrigerator / gas-flow system with
PID feedback. Closes the chamber → enables far more experiment types
(low-T phase transitions, oxidation-sensitive samples, etc.).

**Action:** Survey candidate hardware (Eurotherm, Lakeshore, etc.) —
choice TBD by operator. Design as a separate hardware abstraction
layer (parallel to DAQ). Add T_ambient / setpoint / flow signals,
PID command path, safety interlocks for chamber sealed-state.
**Significant scope** — multi-month feature, not a fix.

### P1-24. Closed-loop (feedback) temperature control

**Priority: medium.** **Where:** new control layer over
`back/experiment_manager.py` / `back/modes.py`; iso is the easiest first test
bed (single setpoint), but the loop is mode-agnostic.

**What:** today every mode is open-loop: a commanded voltage profile is played
out on AO and the resulting temperature is only *measured*, never *corrected*.
Add a closed-loop controller that adjusts the drive in real time so the chip
tracks a temperature setpoint (and, importantly, does not overshoot/overheat).

- **Controller:** PID in the Laplace (s-domain) formulation. The derivative
  term is what bounds overshoot and protects the chip from overheating; tune
  for the chip's fast thermal time constant. (User note said "Laplacian" —
  read as the s-domain transfer-function / derivative term; confirm the exact
  formulation with the physicist before implementing.)
- **Actuator:** `Uref` is the direct drive signal we already command, so it is
  the natural control handle — the loop modulates `Uref` (within the
  `safe_voltage` clamp) instead of replaying a fixed profile.
- **Measured variable / error:** `temp-hr` (the high-rate temperature and its
  change over time) feeds the negative-feedback path; error = setpoint - temp.
- **Prior art:** the legacy Bondar / uCal implementation did **not** account
  for feedback properly — do not port it verbatim; treat as a clean design.
- **Advanced option (research / open question):** state-space ("state-matrix")
  modelling and modern control theory (e.g. LQR / model-based) instead of a
  hand-tuned PID, possibly tied into the calibration. Investigate feasibility
  and whether it buys accuracy over PID. Flagged as a research spike.
- **Reuse:** the same PID path serves the cryothermostat / atmosphere control
  loop (see P1-23).

**Verification (mock first):** drive a step setpoint on the mock, confirm the
loop settles without sustained overshoot; only then tune on real hardware
(HARD STOP — overshoot melts the heater, see the `safe_voltage` rules in
CLAUDE.md). The iso "hold" path (start_iso_hold) is in place to build on.

### P1-25. Replace AD595 cold-junction with a K-type thermocouple converter

**Priority: medium** (accuracy + cost). **Where:** AI ch3 / `Taux` path in
`back/modes.apply_calibration` and `hardware.correct_ad595`;
`shared/channels.py`.

**What:** the AD595 (cold-junction-compensated op-amp on ch3, scaled
100 C/V) is an expensive part of limited value, and its whole-scan averaging
already costs accuracy on slow ramps (~0.5 C drift, see CLAUDE.md and
P2-21 / Martin-calibration-procedure.md). Plan to replace it:

- Read a **type-K (chromel-alumel) thermocouple** through a
  **MAX6675 Cold-Junction-Compensated K-Thermocouple-to-Digital Converter**
  (0 C to +1024 C) instead of the AD595 analog channel.
- **Remove the `Taux` AI channel (ch3)** from the analog pipeline once the
  thermocouple path is in; **repurpose ch3** for chips that carry an on-chip
  **thermoresistor** (ties into P1-19's thermistor / Tamb channel).

**Open / verify before ordering:** MAX6675 is an **SPI digital** device, not
an analog voltage source — it does **not** read on a USB-2637 AI channel
directly and needs an SPI interface (microcontroller / adapter), which is an
acquisition-path change, not just a calibration tweak. Also confirm its
range / resolution (~0.25 C, 12-bit) fit the experiments and whether its
newer successor (MAX31855) is a better choice. Decision pending with the
physicist / EE.

### P1-26. Split codebase: open-source core library vs. proprietary nanocal code

**Priority: high.** **Where:** repo-wide (cross-cutting; tracked here per
request even though it is not back-end-only).

**What:** investigate whether the code can be cleanly separated into
(1) a **general open-source library** — the reusable, instrument-agnostic
parts (DAQ abstraction + mock backend, software lock-in / demodulation, the
calibration framework, settings plumbing) — and (2) **proprietary code
specific to the PIONER nanocalorimeter** (chip calibration coefficients and
fits, the chip-specific modes, heater/guard topology, safety limits).

**Action:** map every module to "generic" vs "nanocal-specific", identify the
API boundary and any leaks across it, decide packaging (two distributions vs
a plugin/extras split) and licensing for each side. Output a short proposal
before any code move. **No code change until the boundary is agreed.**

### P1-27. SPICE digital twin of the analog front-end / board

**Where:** documentation + EDA tooling (cross-cutting; not back-end code).

**What:** build a SPICE model of the board / analog front-end as a digital
twin (per-component SPICE models of each element of the system/board), so the
amplifier loop, the heater-current proxy on ch0, and the thermocouple /
thermistor path can be understood and simulated rather than reasoned about
from the schematic by hand.

**Action / references to evaluate:**
- SPICE component libraries: <https://youspice.com/spice-libraries/>
- Background article: <https://habr.com/ru/articles/948954/>
- Altium Designer (eCAD) ships simulation modules with a SPICE model per
  element — evaluate using it to navigate and simulate the schematics.

Goal: a maintained schematic + SPICE model that documents the real signal
chain (feeds back into P0-3 calibration provenance and P1-25 front-end
changes). Investigation first; deliverable is a model + short notes, not code.

### P1-28. Hardware bring-up on a real USB-2637

**Where:** operator checklist in [docs/hardware-bringup.md](docs/hardware-bringup.md).

**What:** the code preparation for hardware-mode testing has landed (real-vs-mock
status readout, settings-driven `HardwareTrigger`, connect diagnostics, idle-Thtr
guard, sample-count logging). The remaining work needs the physical board and is a
**HARD STOP** per `CLAUDE.md`. Ordered bring-up steps:

1. Install `libuldaq` + `.[hardware]`; confirm the GUI status reads
   `REAL DAQ (uldaq)` and idle Thtr shows `---`.
2. Short fast / slow / iso runs cross-checked against
   [docs/mock-verification.md](docs/mock-verification.md) tolerances; confirm the
   `AI finite scan complete: N / N` log (no short frame).
3. P0-5 skew check (see P0-5): no trigger line on the rig, so measure the residual
   AO/AI skew and, if it matters, implement the per-host software offset-trim.
4. Then the live-chip accuracy items that cannot be pre-validated on the mock:
   P0-4 iso seamlessness at 37.5 Hz, lock-in edge transients (now flagged by
   the `temp-hr_valid` mask), and **fast off-ring** -- validate AO/AI sample
   alignment at >1000 K/s before letting fast read the shared ring (P1-17
   Approach A; slow/iso already stream off-ring on mock).

### P1-30. Quantify / harden the mainline `finite_scan` OVERRUN margin

**Where:** `src/pioner/back/experiment_manager.py` (`_collect_finite_ai`,
`_ring_loop`). Background: the FIFO-overrun incident,
[postmortem/2026-05-23-fifo-overrun-continuous-ai.md](postmortem/2026-05-23-fifo-overrun-continuous-ai.md).

**Done for fast-heat:** `finite_scan(single_shot=True)` now arms AI as
`DEFAULTIO` with a host buffer sized to the whole scan and reads it once at IDLE
(`_collect_finite_ai_single_shot`); `FastHeat.run` uses it. No half-buffer drain
race -> the fast-heat OVERRUN class is removed (the IR-branch fix). Verified on
mock for whole + fractional seconds.

**Still open:**
- **Slow-heat + live streaming stay on the `CONTINUOUS` one-second half-flip
  path** (`_collect_finite_ai` / `_ring_loop`) -- same risk class at 20 kHz x 6
  ch. Decide whether to move slow to single-shot too, or document a sample-rate
  ceiling for the streaming paths. **Mitigated (2026-09-03): the overwrite is
  no longer silent** -- both loops compare the driver's `current_scan_count`
  against the collected count; a finite scan aborts fail-loud (AO zeroed) and
  the ring logs an ERROR + counts the gap (`_ring_overrun_samples`). Confirm
  the real-uldaq `current_scan_count` semantics (monotonic per-channel) at
  bring-up -- the check skips itself if the counter is absent or wrapped.
- **Hardware validation:** the mock cannot reproduce `ULError.OVERRUN`, so the
  fast-heat fix and the slow/live margin must be confirmed on the real board
  (20 kHz x 6 ch x 3 s, bare metal and VM). The B3 sample-count logging
  (`AI finite scan short ...` WARNING) surfaces a short frame at runtime.
- Investigate whether `DEFAULTIO` issues larger DMA transfers than `CONTINUOUS`
  (would further raise the effective drain rate). Not yet verified.

### P1-34. Lock-in reference = measured heater current (AI ch0) -- bench validation

**Priority: high (needs bench confirmation).** **Where:**
`shared/modulation.py`, `back/modes.py`.

**Landed:** `lockin_demodulate` takes an optional `reference` (plus
`reference_phase`); when given it re-references the phase zero to the measured
heater current instead of the synthetic `sin(omega*t)` (amplitude unchanged,
matching Bondar's unit-amplitude reference). Wired into slow/iso via the opt-in
`ModulationParams.use_measured_reference` (settings `Modulation.MeasuredReference`,
off by default), passing AI ch0.

**Remaining (HARD STOP -- real DAQ):**
- Confirm the actual current-vs-AO phase lag magnitude on the bench at the
  production `f_mod` (37.5 Hz) and higher; decide whether to make the measured
  reference the default.
- Extend the measured reference to the **iso FFT path** (`fft_demodulate` still
  uses the synthetic reference; its window-offset phase handling needs its own
  validation before adopting a measured reference there).

### P1-35. Experiment presets (`experiment-config/` TOML)

**Priority: medium.** **Where:** new `experiment-config/` folder, `front/`
(combo-box loader), `shared/` (preset parser).

**What:** let users save reusable experiment presets as commented TOML files in
`experiment-config/`, each holding a preset name, mode (`fast`/`slow`/`iso`),
temperature program (and/or iso target + duration), sample rate override, and
free-text comments documenting the experiment. The GUI gains a preset combo-box
that loads the selected file into the program/mode/rate fields. **Default
selection is empty** (no preset) so nothing is auto-applied.

**Why TOML:** human-editable, comments are first-class (unlike JSON), maps
cleanly to the program-table + metadata shape. Keep the existing `settings.json`
as-is; presets are a separate, optional input layer.

**Action:** define the preset schema (name, mode, program table, rate, notes);
parser with clear errors on malformed files; UI combo lists `experiment-config/
*.toml` by `name`; selecting one populates fields (still requires `Apply` ->
`arm`; the Apply gate). Ship 1-2 example presets with comments.

### P1-36. Chip-presence detection -- gate arm/start/stop

**Priority: medium.** (The `safe_voltage` clamp + heater-zero-on-abort already
protect the chip, so this is a convenience/safety-assist, not a release blocker;
software can't guard a GUI crash anyway -- bring-up stays attended.) **Related:**
P2-24 (heater broken/shorted thresholds).

**Approach (DECIDED with physicist):** **passive, read-only** -- watch the
thermopile signal in the live AI stream; the level/character changes when a chip
is connected (open vs terminated input). **No AO is driven.** Physically an
"open-input vs terminated-input" test on the high-gain thermopile channels
(`Umod` ch1, `Utpl` ch4; `UHTR` ch5 as cross-check). The read-only detection +
"Check chip" report already exist in code (`back/chip_presence.py`,
`DeviceController.chip_presence_report` / `chip_present`, the `ChipPresence`
config block, **disabled by default**); only the bench-tuning + gating below
remain.

**Remaining (needs bench):** with a chip in vs out, use the GUI "Check chip"
report to **pick the discriminating channel + strategy + threshold**; put them in
the `ChipPresence` block and set `Enabled: true`. Then **wire the arm/start/stop
gating** (`chip_present()` is advisory only today -- nothing consumes it for
button-enable yet) and re-check at `arm`. Open questions to confirm on the bench:
does the "no chip" state rail/saturate (easy threshold) or only shift slightly
(needs a wider window + careful threshold)? which channel is the cleanest
discriminator? distinguish "no chip" from "broken/shorted heater" (P2-24) or is a
single present/absent flag enough? **Do not enable gating from a guessed
threshold.**

### P1-37. Minimise fast-heat start jitter (no trigger on rig)

**Priority: medium.** **Where:** `back/experiment_manager.py` (`finite_scan`
single-shot path), `back/modes.py` (`FastHeat`). **Related:** P0-5 (skew),
P1-17 (fast off-ring, blocked on P1-28).

**What:** without a hardware trigger the AI-arm -> AO-start gap has variable
latency (jitter), skewing the captured leading edge of the ballistic event.
Two practical mitigations (the real cure -- a trigger line -- is deferred,
P0-5/P1-18):
1. **Tight critical section:** issue AI-arm then AO-start back-to-back with no
   logging / allocation / GC between them, on one thread. Shrinks the mean gap
   and its variance.
2. **Post-hoc edge detection:** fast captures leading baseline, so the rise is
   in the data -- align the analysis to the detected edge instead of commanded
   t=0. Removes jitter's effect on alignment entirely (robust fix).

**Verification:** on real HW, measure the spread of the detected edge position
across repeated identical fast runs before/after; mock cannot reproduce the
jitter.

### P1-38. Per-segment rate validation for multi-segment programs

**Mechanism DONE 2026-06-06** (`back/modes._validate_program_limits`, called from
`BaseMode.arm`; config `Experiment settings.Limits` parsed into
`settings.ExperimentLimits`). Temperature programs are rejected fail-loud when
out of the heating-only range `[min_temp, max_temp]` or when a per-segment dT/dt
falls outside `[min_heat_rate, max_heat_rate]` (heating) / `[min_cool_rate,
max_cool_rate]` (cooling, magnitude; cool = passive-limited). `null` on any
single bound disables that one check. The `Limits` block is **per-mode**
(`{"fast": {...}, "slow": {...}, "iso": {...}}`, parsed by
`parse_experiment_limits_by_mode` into `BackSettings.limits_by_mode`; a flat
block stays valid as back-compat and applies to every mode); `arm()` picks the
set matching the mode name. Committed defaults: fast 0..300 C / 100..100000 K/s,
slow 0..200 C / 0.1..60 K/s, iso 0..200 C / no rate bound. The GUI
(`front/mainWindow.py`) catches the arm-time `ValueError` and blocks the launch
with an `ErrorWindow` (fast/slow `fh_arm`, iso `set_temp_volt`). Tested in
`test_back_settings.py` (per-mode + flat + min/max parse) + `test_modes_e2e.py`
(arm rejects over-temp / too-fast cool / too-slow heat, accepts heat-iso-cool in
range).

**Remaining (one bench check):** the committed temperature ranges and heat-rate
bounds are intentional operator-set values and are fine as-is. The single
hardware-dependent item is the **`MaxCoolRate`** ceiling: the chip has no active
cooling (P1-23), so it cannot cool faster than passive dissipation at heater=0.
A program commanding a cool segment faster than the achievable passive rate would
pass validation but the chip would not track it. Verify on the bench that the
committed `MaxCoolRate` (100000 K/s fast, 60 K/s slow) does not exceed the
measured passive cool rate (ties into P0-5 / the soak run); cap it to the
measured value if it does. Lower-rate controlled cooling in slow keeps the heater
on (drive-limited, already fine) -- this is only about the upper passive bound.

### P1-40. Choose the proper location for session log files

**Priority: medium.** Per-session GUI logging is implemented
(`shared/logging_setup.configure_logging`, called from `runUI` before the window
is built; per-session file `pioner_session_<start-ts>.log`, INFO lifecycle logs
across connect/disconnect/arm/run/stop/sample-rate/iso/calibration).

**Stopgap:** the files currently go to the repo's `logs/` folder (git-ignored).
This is fine for dev but wrong for an installed app. **Decide the proper
location** and point `configure_logging(log_dir=...)` at it: a platform
user-data/cache dir (e.g. `~/.local/share/pioner`, macOS `~/Library/Logs`,
Windows `%LOCALAPPDATA%`), or a path configurable in settings. Also decide a
**rotation / retention** policy (size or age cap) so the dir does not grow
unbounded, and whether the Pi back-end and the GUI should log to different
places. Until then `logs/` is the documented stopgap.

### P1-41. Serious session statistics / telemetry (beyond the MVP)

**Priority: low.** An MVP exists (`shared/session_stats.SessionStats`): an
in-memory `Counter` of discrete actions (connect, arm, arm_rejected,
run_started/finished, stop, iso_set/off, chip_check), logged as a one-line
summary at GUI close. Enough to eyeball "what happened this session".

**What a real version would add:** per-run **timings + metadata** (mode,
programmed duration vs actual, rows, completed-vs-aborted, which limits/rejection
fired); **persistence** across sessions (a stats file or small sqlite under the
log/data dir) so usage accrues instead of vanishing at close; **aggregates**
(uptime, total runs, mean run duration, rejection/abort rate) and maybe a small
GUI panel or an end-of-session report. Decide what is actually useful to the
operator/maintainer before building -- keep it from becoming heavyweight
telemetry. Ties into the log-location decision (P1-40).

### P1-42. Chip-specific config profiles (select a chip in the UI)

**Priority: medium.** **Where:** `shared/` (profile schema + loader),
`front/` (chip selector + apply), `back/modes` + `shared/calibration` +
`settings.ExperimentLimits` (consumers, mostly already in place).

**What:** different chip types have different physical and safety parameters.
Today those are scattered: the calibration JSON holds the polynomials +
`safe_voltage`, the `Limits` block holds the temperature/rate caps, modulation
defaults live in `settings.json`, and the operator wires the right calibration
file by hand. Bundle them into named **chip profiles** -- one file per chip
type -- and let the operator pick the chip from a UI dropdown so every
downstream setting is substituted consistently (no hand-matching files).

**A chip profile holds (at least):**
- safety: `safe_voltage` (per chip -- this is the authoritative source, not a
  global default), heater broken/shorted R thresholds (P2-24);
- calibration: the full coefficient set (`ttpl*`, `thtr*`/`thtrd*`, `theater*`,
  `ihtr*`, `uhtr*`, `ac*`, `rhtr`, `rghtr`) + the `Hardware` block (gains,
  AD595) -- i.e. what `Calibration` already reads;
- experiment limits: `min`/`max` temperature and per-segment rate caps (today's
  `Limits` block, feeds `ExperimentLimits` / `_validate_program_limits`);
- sensible defaults: e.g. modulation `f_mod` / amplitude for this chip;
- metadata: chip name/model, free-text note, calibration provenance/date.

**Action / open design questions (decide before building):**
- **Schema + location.** New `chip-config/` folder, one file per chip
  (TOML for human-editable comments, or reuse the calibration JSON shape with
  an added safety/limits/defaults block?). Decide whether a profile *embeds*
  the calibration or *references* a calibration file by path.
- **Selection + substitution.** A `front/` combo lists `chip-config/*` by name;
  selecting one loads it into the active `Calibration` + `ExperimentLimits` +
  modulation defaults, repopulates the calib/limits/modulation UI fields, and
  updates the live readout. Re-uses the existing `apply_calibration` /
  `parse_limits` / `parse_modulation` consumers; the new part is the bundling +
  one apply path. **Default selection empty** (nothing auto-applied) so a
  connect still falls back to the bundled default.
- **Relation to existing items.** Generalises the current single-calibration
  flow; `safe_voltage` provenance for P2-24 lives here; distinct from **P1-35**
  (experiment presets = temperature *programs*, not chip parameters -- the two
  compose: pick a chip, then pick a program). Persist the selected chip with
  the session (so a re-connect restores it).

**Why medium:** real bring-up has multiple chip types; hand-matching
calibration + safe_voltage + limits per chip is error-prone and a wrong
`safe_voltage` can damage the chip. Not a release blocker (the manual
calibration-file flow works), but high operator value once more than one chip
is in use.

### P1-43. Developer mode (hidden, key-combo gated)

**Priority: high.** **Where:** `front/mainWindow.py` + `front/mainWindowUi.py`
(gate visibility/enable of dev-only widgets), small state flag on the window.

**What:** a hidden **developer mode** that ordinary operators never see, entered
by a key combination (e.g. a chord / a modifier+key sequence). When off (the
default), low-level, unsafe, or diagnostic controls are hidden or disabled; when
on, they appear. Keeps the normal UI clean and prevents an operator from
accidentally reaching a path that can damage a chip.

**What lives behind it (initial set; extend over time):**
- **raw-`volt` programs** -- the direct, un-calibrated heater-voltage path
  (`{"volt": [...]}`, the "advanced raw points" radio). Normal users only get
  temperature / segment programs (which are clamped + validated); raw-volt is a
  dev/diagnostic escape hatch. (Ties into the heater-channel `safe_voltage`
  fail-loud check discussed for raw-volt.)
- debug / diagnostic buttons (e.g. `print_debug`, scope internals), mock/test
  toggles, advanced calibration internals, and similar maintainer tools.

**Normal-user view (dev mode OFF) -- UI simplification (idea, confirm w/ operator):**
- **Hide the Signals/scope display** -- the raw signal plot is a dev/diagnostic
  tool; the operator does not need it.
- **Hide all voltage-based entry** -- raw-`volt` programs and fast-heat
  parameters entered as voltage. Operator works in temperature units only.
- **Modulation in temperature terms.** Instead of raw AC `amplitude (V)` /
  `offset (V)`, let the operator set only: **frequency**, **offset (degC)**, and
  **delta-T (degC)** (the temperature swing on the modulation heater), plus a
  **trigger checkbox**. Derive the AC voltage from the chip calibration (T->V
  on the modulation heater); the dT<->AC-amplitude mapping depends on the
  operating point and is not linear -- **confirm the model with the physicist**
  before building (do not assume a simple scale).
- **Drop the bottom diagnostic-readout panel** for normal users; replace with a
  small **mnemonic / colour status**: chip-connected indicator, signal-OK /
  signal-problem indicator, run state, etc. (the live numbers stay available in
  dev mode). Ties into chip-presence detection (P1-36).

**Action / open questions (decide before building):**
- **Entry mechanism.** Which key combination (a `QShortcut` chord vs a
  modifier+click vs a typed sequence); make it non-obvious but documented for
  maintainers. Decide whether it also needs a settings flag / env var for
  headless/dev launches.
- **Indication + persistence.** Show an unobtrusive "DEV" indicator when active;
  default **off** every session (do not persist on), so a normal launch is
  always the safe, clean UI. Toggle is session-only.
- **Gating model.** One `self._dev_mode` flag drives `setVisible`/`setEnabled`
  on a registered set of dev widgets; arm/safety validation stays enforced
  regardless of dev mode (dev mode reveals controls, it does NOT bypass the
  `safe_voltage` / limits guards). Add offscreen tests that the dev widgets are
  hidden by default and appear after the toggle.

**Why high:** raw-volt and other low-level paths are reachable today with only a
warning; hiding them behind an explicit dev gate is a real safety/UX win before
real-chip operators use the GUI.

### P1-44. Per-channel AI input ranges + auto-gain -- from IR-branch

**Priority: high.** **Where:** `back/ai_device.py` (per-channel queue),
`shared/settings.py` (per-channel range config), new `front/` gains panel.

**What:** mainline arms every AI channel at one global `RangeId` (+/-10 V). The
heater-current proxy (ch0) and thermopile channels swing far less than 10 V, so
most of the 16-bit ADC range -- and the signal-to-noise on `Uhtr`/`Uref`/`Umod`
-- is wasted. IR sets a **per-channel input range queue** (uldaq
`a_in_load_queue` + `AiQueueElement`) and an **auto-gain** that picks the
tightest range from the live signal level
([ai_device.py:159](pioner-IR-branch/pioner_app/hardware/ai_device.py#L159),
`_maybe_apply_autogain` in
[daq_controller.py:169](pioner-IR-branch/pioner_app/hardware/daq_controller.py#L169)),
plus an `InputGainsPanel` (vertical sliders + auto-gain checkboxes, persisted)
([input_gains_panel.py](pioner-IR-branch/pioner_app/ui/widgets/input_gains_panel.py)).

**Why high:** direct improvement of the measured signal quality on the real
board -- the noise floor on the small thermopile / current-proxy channels is the
limiting factor for C_p resolution. Worth doing for bring-up.

**Action:** port the per-channel queue setup into `back/ai_device.py` (IR's is
the cleanest part of that branch); add per-channel range to the AI settings;
add the gains panel (depends only on `set_channel_gains`). **Verify on real
hardware** -- per-channel ranges change the LSB scaling, so re-check that
`apply_calibration` still sees volts correctly (the range affects raw->V). Auto-
gain thresholds (IR uses 0.92 / 0.12 + 500 ms debounce) are bench-tunable, not
load-bearing defaults. IR has no tests -- add them.

### P1-45. `DiskRecorder.mark_start` can land one half-buffer granule early

**Priority: medium (silent 0.5 s program misalignment).** **Where:**
`back/acquisition/disk_recorder.py:161` (`mark_start`),
`back/experiment_manager.py` (`_ring_loop`).

**What:** the ring worker appends data in half-buffer granules (0.5 s) and only
does so when its poll observes the flip. `mark_start` drains "everything
available now" and marks that row, so a granule that completed just before
`mark_start` but has not been appended yet is counted as *run* data instead of
*baseline* data. The recorded program `t=0` is then one granule (0.5 s) off and
`finalize_raw_to_h5` aligns `Uref` to the wrong samples -- silently.

**Why it matters now:** the race window is exactly the ring worker's poll
period (1 ms today, so ~0.2 % of runs). This is why `_ring_loop` was **not**
slowed down when `_collect_finite_ai` moved to `_flip_poll_interval` -- a
50 ms poll would put the window at ~10 % of runs.

**Action:** close the race instead of keeping the poll fast. Either have
`mark_start` ask the manager to synchronously drain any completed half before
marking (a `flush_ring()` on `ExperimentManager` that runs the same
flip-detection step under the ring lock), or timestamp granules and mark by
time rather than by row count. Then `_ring_loop` can adopt
`_flip_poll_interval` too. **Verify:** a test that completes a granule,
delays the worker, calls `mark_start`, and asserts the mark still lands after
that granule.

### P1-46. (front-end) GUI calibration handling loses or misapplies calibrations (audit F12-F16)

**Priority: high** (wrong temperatures, silently). **Where:**
`front/calibWindow.py`, `front/mainWindow.py` (`apply_calib`, `_after_connect`),
`back/device_controller.py` (`load_calibration`),
`src/pioner/settings/default_settings.json`.

- **F12 -- "Save && Apply" in the calibration dialog saves nothing.** No file
  is written, the edited coefficients are ignored (only the comment is read
  back), a debug `print` is left in, and `calib_path` is pointed at the file
  that was never written, so the next start shows an error
  (`front/calibWindow.py:325-339`).
- **F13 -- Apply silently overwrites `settings/calibration.json` and validates
  only afterwards.** `apply_calib` (`front/mainWindow.py:742`) hands the file
  to `load_calibration`, which rewrites `CALIBRATION_FILE_REL_PATH`
  (`back/device_controller.py:425-432`) before anything is checked: an
  R-corr-trimmed working copy is lost without a prompt, and the GUI cannot save
  it elsewhere. A path that does not exist does nothing, with no message.
- **F14 -- the calibration viewer shows wrong units and hides fields.** "Uhtr,
  mV" is really V, "Ihtr, mA" is the V current proxy, and the R field labelled
  in ohms is dimensionless V/V (see the calibration-dimensions rule in
  CLAUDE.md); the Thtr formula omits `thtrcorr`, so the R-corr result is
  invisible; gains, the idle floor and the broken/shorted thresholds are not
  shown; the "000.000" labels never update; "Reset" refreshes neither the
  fields nor the saved path (`front/calibWindow.py:92-159`, `:341`).
- **F15 -- the default-calibration check compares path strings**
  (`self.settings.calib_path == DEFAULT_CALIBRATION_FILE_REL_PATH`,
  `front/mainWindow.py:498`). It fails when the same file is stored as a
  relative path (launch from the repo root); the default then goes through
  Apply and overwrites `calibration.json` (F13). Compare resolved paths.
- **F16 -- every fresh install starts with an error pop-up.** The bundled
  `default_settings.json:43` points `CalibrationPath` at
  `./settings/default_calibration.json`, which is never created (the bundled
  default lives in `src/pioner/settings/`).

**Fix direction:** write a calibration only on an explicit, confirmed Save to a
path the operator picks; validate before writing; never overwrite
`calibration.json` implicitly; show real units and every coefficient the
pipeline uses. **Verify:** GUI tests -- Save && Apply writes the edited
coefficients to the chosen file and applies them; Apply of an invalid or
missing file changes nothing and reports it; a relative default path is
recognised as the default.

### P1-47. (front-end) Settings dialog Load/Save broken; dead settings (audit F17, F19)

**Where:** `front/mainWindow.py` (`save_settings_to_file` :1612,
`load_settings_from_file` :1629), `front/configWindow.py`, `shared/settings.py`
(`UISettings`).

- **F17 -- Load/Save in the config dialog are broken.** Cancelling Load passes
  an empty path, so all settings are reset to defaults and the file is called
  "corrupted"; saving to a new file crashes with `FileNotFoundError` (the
  target is opened for reading first, `front/mainWindow.py:1619`); a
  successful Load disconnects the device without saying so (refused during a
  run or hold since the F9 fix, but still silent when idle).
- **F19 -- dead settings.** "Tango host" (`front/configWindow.py:55-61`,
  `:113`) is parsed and saved but never used to connect
  (`TangoDeviceController.connect` uses only `device_proxy`); a calibration
  path typed into the field is used by Apply but never saved
  (`settings.calib_path` changes only via Browse); the UI keys
  `Plot.ChannelIndices`, `Demod.WindowPeriods` and the `DemoAO` block are
  parsed by `UISettings` but read nowhere else. (The data-path field is
  read-only and `Ring.MaxSeconds` is used since the F1-F11 fixes.)

**Fix direction:** Cancel is a no-op; Save builds the file from the settings
(no read of a missing target); confirm before a Load disconnects; wire or
remove each dead field / key. **Verify:** GUI tests for Cancel-Load (settings
unchanged), Save to a new file, and the Load-while-connected prompt.

### P1-48. (front-end) Launch / backend selection misleads (audit F25, I7)

**Priority: high (safety).** **Where:** `src/pioner/runUI.py:29-61`,
`front/mainWindow.py` (`set_connection`), `back/device_controller.py`
(`TangoDeviceController`).

- **F25:** plain `python -m pioner.runUI` tries the Tango path whenever
  `tango` imports (it does in the dev venv), although that path is documented
  as unverified -> an error pop-up, then a mock fallback. The "run without
  hardware" checkbox and `--mock` select `LocalDeviceController`, which binds
  a **real USB-2637 if one is attached** -- an operator who expects a mock can
  drive a chip. A Tango failure silently falls back to local, and the exit
  code of `app.exec()` is dropped (`runUI.py:61`).
- **I7 (investigate) -- Tango path:** `set_timeout_millis(10000000)`
  (`back/device_controller.py:1072`) lets a network stall freeze the GUI
  thread for ~2.8 h; the base `start_iso_hold` fallback runs a blocking
  `run()` on the GUI thread, so an endless hold over Tango cannot be stopped
  from the GUI; Tango `heater_off()` can only stop the device-side run (the
  GUI shows `UNCONFIRMED`). Hide the Tango option until P1-6 repairs it?

**Fix direction:** default to the local backend; make "mock" mean mock (force
`mock_uldaq` when asked, or label the option honestly); never fall back
silently; `sys.exit(app.exec())`.

### P1-49. (front-end) Live view and Values readouts mislead (audit F21-F24, F26, I8, I9, I13)

**Where:** `front/mainWindow.py` (`_live_tick` :283, `_update_live_values`
:320), `front/mainWindowUi.py` (scope :514-515, Values panel :537-697),
`front/scope_controls.py`, `src/pioner/settings/default_ui_settings.json`.

- **F21 (rest):** the live ring now follows `Ring.MaxSeconds` (4 s), matching
  `Sliders.XShiftMaxSeconds`, but `Sliders.XWindowMaxSeconds` is 10 s: a window
  longer than the ring silently shows only 4 s. Cap the window at the ring
  depth (or validate the pair in `UISettings`).
- **F22:** the heater channels never fit on the scope -- the Y span tops out
  at `Sliders.YSpanMaxV` 0.1 V around a fixed ~5 mV midpoint
  (`default_ui_settings.json:50-51`); the scope axes have empty labels
  (`front/mainWindowUi.py:514-515`).
- **F23:** the Values numbers come from the scope's (shifted) view window, so
  moving X-shift makes the "live" values stale; each value is a single raw
  last sample, so it jumps with the modulation.
- **F24:** "T htr dyn" (`front/mainWindowUi.py:612`) shows `temp-hr` (the
  thermopile temperature from the Umod channel), not a heater temperature;
  T htr is blanked during fast/slow runs (`_heater_driven` is set only by iso,
  `front/mainWindow.py:1538`, `:1558`); in raw-points mode with "Time (s)" the
  program plot shows ms values on a seconds axis (`_build_tables_from_raw`,
  `front/mainWindow.py:1130-1133`).
- **F26:** 8 of the 14 Values readouts never update (R htr abs/dyn, I htr,
  Amplitude, Offset, Power, Phase, T-error); the two "reset" buttons and the
  Phase "> 0 <" do nothing, and the T-error "> 0 <" runs `print_debug`. Wire
  them or hide them (see P1-43 developer mode, P2-27 phase zeroing).
- **I8 (decide):** the scope labels AI ch0 "Uref"
  (`default_ui_settings.json:10`), but in result files `Uref` is the commanded
  voltage. Rename the scope label (the result column `Uref` itself stays, per
  the conventions).
- **I9 (decide):** "U mod htr" shows raw ADC millivolts (`* 1000`,
  `front/mainWindow.py:351-352`), not divided by the ~121 front-end gain, and
  with no unit. Decide what operators should see.
- **I13 (check on the target laptop):** calibration + FFT run on the GUI
  thread every `Plot.RefreshIntervalMs` (250 ms), and arming fast raises the
  live stream to 20 kHz -- check responsiveness.

### P1-50. (front-end) Processing / result widgets lose data or crash (audit F31, F32)

**Priority: high for F31** (it rewrites raw files). **Where:**
`front/procFastHeatWidget.py:394-408`, `front/resultsDataWidget.py:210-260`.

- **F31 -- "Process fast heating":** averaging favours later files (three
  files give A/4 + B/4 + C/2); "Average" averages all files although it is
  enabled by the selection; **"Save to source file" is on by default, so raw
  files get rewritten in place**; it crashes if Calculate is pressed before
  Display rate, or the iso spinboxes are touched before a region is set; the
  "empty power" curves plot the experiment power; its QThreads read widgets
  outside the GUI thread. P2-31 says not to ship this math as-is -> hide the
  "+" tab entry until P2-31 lands.
- **F32 -- baseline tools in `resultsDataWidget`:** crash on an empty plot and
  after "Please select a curve"; a cursor at index 0 silently aborts; the tools
  also appear on the live Signals and Program plots, where they make no sense.

### P1-51. (front-end) Open questions from the GUI audit (I1-I4, I6, I11)

Investigate / decide first; each becomes a fix only once answered.

- **I1 (safety) -- the tracked working calibration allows 9 V.**
  `settings/calibration.json:44` has "Heater safe voltage" 9.0, while the
  bundled default was lowered to 8.0
  (`src/pioner/settings/default_calibration.json:44`). Is 9 V right for this
  chip? Also decide whether `settings/*.json` and `data/*.h5` should be
  tracked at all.
- **I2 -- iso drives fewer outputs than fast/slow.** Fast/slow programs carry
  ch0 at 0.1 V and a ch2 2.5 V gate that drops 1 ms before the end
  (`_arm_with_tables`, `front/mainWindow.py:1202-1236`); iso drives only ch1.
  Does iso need the ch0 bias? Are 0.1 V / 2.5 V / 1 ms right? (Kept in code,
  not in the operator config, until there are documented safe bounds.)
- **I3 -- raw-points programs get a hidden (0 ms, 0) first point**
  (`np.insert`, `front/mainWindow.py:1129`). It can turn the first row into a
  steep ramp and trip the rate limits with a confusing message. Intended?
- **I4 -- Disconnect / window close wait for an aborted run on the GUI
  thread** (`Run.StopJoinTimeoutSeconds`, default 3 s;
  `front/mainWindow.py:553`) and then tear the backend down, while a long slow
  run may still be finalizing its file. Measure finalization time on real
  data; consider a non-blocking wait.
- **I6 -- a failed Arm leaves the back-end half-updated.**
  `LocalDeviceController.arm` stores the new `_mode_name`
  (`back/device_controller.py:579`) and may switch the sample rate before the
  mode is built; if the build fails, the previous mode object stays armed under
  the new name. The GUI refuses Start without a successful Arm, but scripts are
  exposed. Commit name, mode and rate together only on success.
- **I11 -- screen fit:** minimum window height 800 px
  (`front/mainWindowUi.py:12`) and many fixed sizes; check on the actual lab
  screens.

---

## P2 — code quality / DX

### P2-2. Typo: "(former Nanocal)" → "(formerly Nanocal)"

**Where:** `pyproject.toml:11`, possibly `README.md`.

### P2-3. `pyproject.toml`: add a console_script for the Tango server

**Action:** `pioner-tango = "pioner.back.nanocontrol_tango:NanoControl.run_server"`.

### P2-4. Route all entry points through the single logging setup

**Where:** `shared/logging_setup.configure_logging` exists (P1-40) and the GUI
(`runUI`) uses it. **Remaining:** route the Tango server
(`back/nanocontrol_tango.py`, currently its own `logging.basicConfig`) and the
mock smoke (`back/debug.py`) through `configure_logging` too, so CLI / Tango /
GUI share one setup and one log-file convention.

### P2-5. Inconsistent type-hint style

**Action:** `ruff format` plus an explicit style guide. PEP 604
(`X | None`) plus `from __future__ import annotations` everywhere.

### P2-7. `is_int_or_raise` name does not match behaviour

**Action:** rename to `validate_int(value, *, name="value")`. Keep the
old name as an alias for one release.

### P2-8. Duplicated HDF5 saving in legacy facades

**Where:** `src/pioner/back/fastheat.py:86-107`,
`src/pioner/back/slow_mode.py:65-95`.

**Action:** extract to `pioner.back.hdf5_export.save_experiment(...)`.

### P2-10. Remove or implement `FAST_HEAT_CUSTOM_FLAG`

**Where:** `src/pioner/back/fastheat.py:55-68`

**What:** the parameter is accepted, stored, but never read anywhere.

### P2-11. `AiDeviceHandler` test coverage

**Action:** add `tests/test_ai_device.py`:
- Buffer re-allocation on `samples_per_channel` change.
- `scan()` without `allocate_buffer` raises `ValueError`.
- Hard `RuntimeError` when the AI device reports zero SINGLE_ENDED
  channels (the device raises instead of silently falling back to
  DIFFERENTIAL; see `ai_device.py:73`).

### P2-12. Legacy `fastheat.FastHeat` / `slow_mode.SlowMode` have no tests

**Action:** `tests/test_legacy_facades.py` — run fast/slow through the
legacy classes, confirm the HDF5 file is created with the expected
structure.

### P2-13. Direct unit test for the half-buffer flip

**Action:** drive `_collect_finite_ai` against the mock with a
deterministic ramp `0..N`. After 5 s, assert all `N × 5` samples are
present, no duplicates, no gaps.

### P2-14. `Calibration.get_str` round-trip test

**Action:** `Calibration.get_str → json.loads → check field equality`.

### P2-15. `tests/conftest.py`: drop the `sys.path` hack

**Where:** `tests/conftest.py:11-12`

**What:** duplicates `pyproject.toml [tool.pytest.ini_options].pythonpath
= ["src"]`.

### P2-16. `parse_modulation` has a function-local `import`

**Where:** `src/pioner/shared/settings.py:114`

**Action:** move `from pioner.shared.modulation import ModulationParams`
to the top of the file.

### P2-17. `IsoMode._build_profiles` returns a 1-sample profile when AC is off

**Where:** `src/pioner/back/modes.py:472-476`

**What:** `{ch: np.array([prog.values[0]])}` — a single sample. Any code
that reads `voltage_profiles` without knowing about DC iso will be
surprised. (FIX A made `apply_calibration` tile this correctly, but the
data type asymmetry remains.)

**Action:** either return a full `n = sample_rate` line, or do **not**
return a profile at all for DC-only (separate `_dc_voltages: Dict[str,
float]`, checked in `run()`).

### P2-20. Port simpleFastHeatWidget segmentation feature from IR-branch

**What:** IR-branch's
[pioner_app/ui/widgets/simpleProcessWidget.py](pioner-IR-branch/pioner_app/ui/widgets/simpleProcessWidget.py)
lets the operator segment a recorded experiment (full trace / heating /
cooling / isotherm) and display only the segments of interest for
fit / inspection. Useful workflow that mainline doesn't have.

**Action:** Port the segmentation UI to mainline's `resultsDataWidget`
(or a new dedicated widget). ~600 lines from IR-branch, mostly
self-contained (silx + numpy + h5py only). ASCII cleanup needed.

### P2-21. Physical Ihtr calibration in SI units (low priority)

**What:** current production calibration uses `ihtr0=0, ihtr1=1`, so
`ih = V_ch0` (volts, not amperes) and `Rhtr` is dimensionless V/V. The
`Thtr` polynomial is fitted against this proxy directly. To calibrate in
proper SI units (ih in amperes, Rhtr in ohms), the transfer function of
the amplifier loop on AI ch0 must be measured. Low priority — the
proxy-based calibration works for relative temperature measurements.

**Interim guard:** `tests/test_calibration.py::test_default_calibration_pins_identity_constants`
pins `ihtr0/ihtr1/uhtr0/uhtr1` and the Thtr/Theater/amplitude polynomials to
their identity values, so they cannot silently drift before this SI
recalibration procedure is defined. When P2-21 lands, update that test with
the new measured coefficients in the same commit.

`tests/test_apply_calibration.py::test_rhtr_units_are_ohms_with_si_calibration`
already exercises the *hypothetical* SI path (`ihtr1 = 1/R_shunt`, `Rhtr` in
ohms); it documents the target arithmetic and can become the production unit
check once real coefficients are measured. **This is the low-priority "revisit
the heater-current calibration" task** (raised 2026-06-06).

### P2-22. Progress bar for slow/iso experiments (low priority)

**Where:** `src/pioner/front/mainWindow.py`

**What:** slow and iso scans run for tens of seconds with no UI feedback.
Add an artificial progress bar driven by elapsed time vs expected
`total_ms` from the armed program. Can be a `QProgressBar` updated by a
`QTimer` in `run_mode()`.

### P2-23. IR-drop-corrected heater voltage `Uhtr_eff` -- from Bondar uCal

**What:** Bondar shows the voltage across the heater itself, not the raw ch5
feedback, by subtracting the shunt IR drop: `Uhtr_eff = AI5 - AI0`
(Bondar-uCal.md §10.9 / Unit1.cpp:1172-1183, per-buffer mean). PIONER computes
both raw channels in `apply_calibration` but never derives this. Add a
per-sample derived column `Uhtr_eff`. Cosmetic/diagnostic, not physics.

### P2-24. Heater broken/shorted detection -- from Bondar uCal

**Landed (foundation):** `Calibration.r_heater_broken` / `r_heater_shorted`
thresholds (read/written in the calibration JSON) + `classify_heater_resistance`
(`ok`/`broken`/`shorted`/`unknown`); `LocalDeviceController.heater_health_report`
takes the median proxy `Rhtr` over a recent powered AI window and classifies it;
GUI "Check heater" button shows the verdict. **Read-only -- drives no AO and does
NOT gate a run.** Defaults are conservative starting values from Bondar
(broken > 9000, shorted < 50) **in the dimensionless proxy domain** (V/V, not
ohms -- the production proxy R is numerically ohm-like at room temperature, but
this is calibration-specific).

**Remaining (bench / harder):**
- **Tune the thresholds on the bench** (normal chip / open / shorted -> read the
  proxy R, set the values). Do NOT gate a run on guessed numbers (same caveat as
  P1-36). Move the per-chip values into the chip config (**P1-42**).
- **Decide whether to gate** arm/start on `broken`/`shorted` (auto-abort +
  `zero_ao`) or keep it advisory; if gating, run the check on the first powered
  samples and handle start-up transients (the report already uses the median).
- **Relation to P1-36** (passive chip-presence): one is "is a chip there?" (no
  power), the other "is the powered heater intact?" -- decide if they stay two
  signals or fold into one present/healthy verdict.
- **`ih` idle floor** is now the calibration field `Ihtr idle floor`
  (`Calibration.ih_idle_floor`, default 5e-4 V in the proxy domain -- just
  above the mock's 0.5 mV noise, so a cold heater reads "unknown" instead of a
  verdict computed from noise). Bench-tune it on real hardware (the real
  idle/noise level may differ, see P0-3) and move the per-chip value into the
  chip config (P1-42).
- **SI units** (P2-21): if `ihtr1 ~ 1/R_shunt` ever lands, thresholds become real
  ohms and Bondar's 9000/50 apply directly.

**Note:** the per-chip `safe_voltage` is chip-specific and belongs in the chip
config (**P1-42**); the bundled default is a conservative **8 V**, the real
ceiling must be confirmed with the physicist/EE before the first powered run
(bring-up prerequisite, P1-28).

### P2-25. Median + symmetric moving-average post-filter helpers -- from Bondar uCal

**What:** Bondar's `filter_it` offers a median smoother + symmetric IIR moving
average for denoising amplitude/phase/temperature traces (Bondar-uCal.md §10.6
/ Unit4.cpp:2672-2723). PIONER leaves all post-filtering to downstream
scipy/pandas. Add `shared/filters.py` (`median_filter`, `symmetric_ma`) as
opt-in post-processing for the result frame / HDF5 export.

### P2-26. Fast-heat exponential-fit deconvolution (`removexep`) -- from Bondar uCal

**What:** Bondar fits a bi-exponential rise+fall around the heater pulse and
subtracts it to recover the small calorimetric signal underneath (Bondar-uCal.md
§10.7 / Unit4.cpp:3085-3121). Useful for extracting heat capacity from noisy
fast-heat traces. Port as an optional analysis helper (`scipy.optimize`).
Advanced/expert feature.

### P2-27. In-situ phase zeroing (`addphase`) -- from Bondar uCal

**What:** Bondar lets the operator zero the lock-in phase reference at the start
of a session and subtracts that offset from all reported phases (Bondar-uCal.md
§10.1 / Unit1.cpp:2596-2605). Add a `phase_offset_rad` to run metadata + a
"zero phase" UI control; apply post-demod. Useful, non-critical.

### P2-28. Auto-save checkpoints on long runs -- from Bondar uCal

**What:** Bondar flushes an autosave every ~10 min during long ramps
(Bondar-uCal.md §5.3 / Unit1.cpp:556-559); PIONER only writes HDF5 at run end,
so a crash during a multi-hour iso/slow run loses everything. Periodically
flush the in-progress frame to an "in-progress" HDF5 group; move to the final
group on clean completion. Reliability feature.

### P2-29. (front-end) 7-LED calibration-deviation bar -- from Bondar uCal

**(front-end).** **What:** Bondar shows a live LED strip of `Thtr - (Ttpl +
Taux)` lighting at +/-1/2/3/5 C (Bondar-uCal.md §10.10 / Unit1.cpp:2929-3021)
-- at-a-glance calibration-drift feedback. Implement as a small PyQt widget in
the live-monitor panel. UX polish.

> Not borrowed from Bondar (reviewed + rejected): X2 harmonic mode (our FFT
> `harmonics=(1,2,3)` is better), Telnet remote protocol (Tango/HTTP supersedes),
> IOtech driver specifics, hardware-license gate, and the `Sleep(rand())` mains
> de-sync jitter (anti-pattern; integer-cycle alignment is the right fix).
> AD595 low-T correction is already applied (`modes.py:234`); only its
> whole-scan averaging drift remains (already noted, P0-3 area).

### P2-30. Profile the pandas pipeline; decide pandas vs numpy by numbers

**Priority: low.** **Where:** `back/modes.apply_calibration`,
`back/device_controller.calibrate_window`.

**What:** the per-sample pipeline uses pandas DataFrames. This is fine today --
the demod hot path is already numpy (`.to_numpy()` before lock-in/FFT), there
are no per-row loops, and streaming/chunked finalize keeps giant frames out of
RAM -- so pandas is **not** a known bottleneck and a rewrite is not justified
without evidence. Two spots carry the real pandas overhead (whole-frame
`copy()`, per-column `Series`, `.loc` masks): `apply_calibration` (per
run/block) and especially **`calibrate_window`, which builds a DataFrame on
every live tick**.

**Action (investigation, not a rewrite):**
- Add a small **bench/profiling script (NOT in CI)** that times
  `apply_calibration` and `calibrate_window` on representative sizes (1 s @
  20 kHz fast block; a slow finalize block; a ~0.2 s live window at the GUI
  refresh rate). Decide by measured numbers, on real-ish data.
- Only if a hotspot is confirmed: numpy-ify the offending path (most likely the
  per-tick `calibrate_window`), keeping pandas as a thin layer at the HDF5 /
  named-column output boundary. Do **not** drop the named-column output or the
  HDF5 pandas layer (clear win there).

### P2-31. Fast-heat post-processing: heat-exchange / power / C_p -- from IR-branch

**Priority: medium.** **Where:** new `front/` analysis widget (+ shared math).

**What:** the physical fast-heat post-processing we currently leave to the
operator's scripts: average N fast-heat scans, sample-vs-reference
heat-exchange correction, and power / heat-capacity extraction
([procFastHeatWidget.py](pioner-IR-branch/pioner_app/ui/widgets/procFastHeatWidget.py),
`average_exp_data` at :414, `empty_G` / `exp_P`). Reuses the generic
fit/smooth/peak/area bricks (`SimpleProcessWidget` / `UniversalResultsWidget` /
`EvaluationWidget`).

**Action / caveats:** port the averaging + heat-exchange/power math; **do NOT
ship as-is** -- in IR `find_iso` is a `pass` stub and parts of the
auto-correction are marked "under development" ([procFastHeatWidget.py:567]).
Re-derive the physics (no tests in IR). Overlaps the generic-analysis part of
P2-20.

**GUI audit findings (I10)** on the current `front/procFastHeatWidget.py`:
its power uses the commanded voltage and the dimensionless proxy R, so it is
not in watts; the Rg/Rh ratio field is unused; the R(T) label shows the
inverse of the relation the code uses; the region-to-spinbox sync probably
never fires (not verified). Its data-loss / crash bugs are P1-50.

### P2-32. `post_hold` block in the experiment profile -- from IR-branch

**Priority: low.** **Where:** `back/modes.py` profile builder.

**What:** IR's fast-heat schema has a `post_hold` block that holds a specified
voltage per channel after the program completes
([experiment_manager.py:404](pioner-IR-branch/pioner_app/core/experiment_manager.py#L404))
-- avoids relays clicking back to 0 V at the end. ~10 lines.

**Safety caveat (load-bearing):** this **conflicts with the heater-safety model**
-- PIONER deliberately drives the heater AO to 0 V on end / disconnect / abort
(`zero_ao`). A `post_hold` that keeps the heater powered after a program would
defeat that. Only admissible on **non-heater channels** (e.g. a guard line), and
must still yield to `zero_ao` on Off/disconnect/abort. Decide with the physicist
whether a non-zero post-program hold is wanted at all before building.

### P2-33. `HardwareBackend` factory (direct / tango ABC) -- from IR-branch

**Priority: low.** **Where:** `back/` (new backend ABC + factory).

**What:** IR has a clean `HardwareBackend` ABC + `factory` (direct-uldaq /
tango) ([backends/base.py](pioner-IR-branch/pioner_app/backends/base.py),
[factory.py](pioner-IR-branch/pioner_app/backends/factory.py)); mainline
hardcodes the direct-uldaq path and Tango lives only on the server side. The
*shape* is right -- worth adopting before widening Tango support. IR's tango
backend is an unfinished stub (raises `NotImplementedError`) -- adopt the
pattern, not the stub. Overlaps the `DeviceController` abstraction we already
have (`Local`/`Tango`) -- evaluate whether that already covers the need before
adding a second layer.

### P2-34. Layered user config (`config.json` <- `config.user.json`) -- from IR-branch

**Priority: low.** **Where:** `shared/settings.py`.

**What:** IR layers a default `config.json` under a `config.user.json` of
overrides via `_deep_update`
([settings.py](pioner-IR-branch/pioner_app/core/settings.py)); mainline reads a
single settings file. Lets operators keep local overrides without editing the
tracked default. Minor DX; partly overlaps the existing
`settings.json` + `settings.user`-style split if/where present -- check before
adding.

### P2-35. F/A/P modulation ramps during slow heat (`AOStreamSHGenerator`) -- from IR-branch

**Priority: low (research).** **Where:** `back/modes.SlowMode`, `shared/modulation.py`.

**What:** IR can ramp modulation **frequency / amplitude / phase** across a
slow-heat scan in discrete `ramp_steps`
([ao_device.py:260](pioner-IR-branch/pioner_app/hardware/ao_device.py#L260));
mainline holds them constant. Niche -- only useful for experiments that sweep
the modulation parameters during a ramp. The chunk-by-chunk API maps onto our
`apply_modulation`. Confirm there is an actual experimental need before building.

### P2-36. `LocalDeviceController.connect` is not atomic

**Priority: low.** **Where:** `back/device_controller.py:305-332`.

**What:** `connect()` opens the DAQ device, builds the `ExperimentManager` and
the AI provider, then calls `provider.on_connect(...)` and only afterwards
registers the `atexit` heater backstop. If `on_connect` raises (an odd sample
rate, or an AI scan that never reaches `RUNNING`, which `start_ring_buffer`
now checks), the exception propagates while `self._daq` / `self._em` stay set:
`is_connected()` then reports True with no stream and no atexit backstop.

**Why it is not urgent:** no AO is driven at connect time, so there is no
heater exposure -- it is a state-hygiene issue, not a safety one.

**Action:** wrap the provider/calibration part in `try: ... except: teardown;
raise` so a failed `connect()` leaves the controller cleanly disconnected.
**Verify:** a test that makes `on_connect` raise and asserts
`is_connected()` is False afterwards.

### P2-37. (front-end) Dead or half-finished GUI elements (audit F27-F30, F33)

- **F27 (rest):** the status bar's "Status:" now shows the last run, but
  "Hardware:" (`hardware_label`, `front/mainWindowUi.py:737`) is never set (it
  could show the backend description); the progress bar never moves (P2-22).
- **F28:** the ramp panel's "Load" button (`loadTxtButton`,
  `front/mainWindowUi.py:443`) has no handler.
- **F29:** the "+" tab half works: 2 of its 4 choices create empty tabs, and
  Cancel leaves the blank "+" page showing (`add_tab_to_mainTabWidget`,
  `front/mainWindowUi.py:798-825`).
- **F30:** "Advanced process control" (`front/SetProg_widget.py:476-513`) does
  not work -- ARM only prints, durations are never read (any Ramp divides by
  zero), double-click handlers pile up and pass the column number as the row,
  switching degC/V relabels values without converting them. The segment editor
  replaces it: remove it.
- **F33:** the window title says "Nanocontol" (typo and old name,
  `front/mainWindowUi.py:11`); the logo path `./res/logo.png` (`:270`) does not
  exist and no image is packaged (`pyproject.toml` package-data is `*.json`
  only); the Help dialog is a placeholder whose e-mail link is not clickable
  (`front/configWindow.py:24`, `:34`); `front/virtualDevice.py` and
  `_iso_timer` / `_cancel_iso_timer` (`front/mainWindow.py:142`, `:1604`) are
  dead code.

### P2-38. (front-end) GUI usability details (audit F34-F36)

- **F34 (rest):** pop-ups are created without a parent window
  (`front/messageWindows.py`; every `ErrorWindow(...)` / `MessageWindow(...)`
  call in `front/mainWindow.py`), so they can open away from the main window.
  (The "Sorry..." title and default-Cancel confirmations are fixed.)
- **F35:** after a mode change Arm / Set grey out until the rate is confirmed
  (`front/mainWindow.py:960-964`), with no hint that Apply is needed.
- **F36:** the program tables are hard to use: the raw table has 100 rows
  (`front/mainWindowUi.py:364`), no scrollbars and no keyboard focus; the
  segment table (20 rows, `:412`) shows about 9; the raw cell editor
  (`TableDelegate`, `:753`) cannot go below 0 and allows only 2 decimals.

### P2-39. (front-end) Front-end code hygiene and Qt-binding portability (audit F37, I12)

- **F37:** star imports in 7 front modules; ~18 PyQt5-only calls (`QRegExp`,
  `pyqtSignal`, `exec_`, direct `PyQt5` imports) although silx abstracts the
  binding; `from silx.io import open` shadows the built-in `open`
  (`front/procFastHeatWidget.py:7`); a duplicated `setItemDelegate` line
  (`front/mainWindowUi.py:761-762`); 5 stray `print(` calls.
- **I12:** the stack is PyQt5 5.15.11 + silx 3.0.0, and Qt 5.15 is (as far as
  we know -- not re-checked) past standard support. Moving to Qt6 needs the
  PyQt5-only calls above replaced first.

---

## P3 — documentation / observability

### P3-1. Document units in `apply_calibration`

See **P0-3**. Doctrine: every numeric operation gets a comment
(`# input: V, output: mV`).

### P3-2. README references `docs/pipeline.md`

**Action:** add a "Pipeline overview" section with one sentence and a
link to `docs/pipeline.md`.

### P3-3. Update Sphinx autodoc against the current package layout

**Action:** `cd docs && make html` — confirm it does not fail.

### P3-4. Public-API docstrings

**Where:** `DaqDeviceHandler.get`, `Calibration.write`,
`IsoMode.ai_stop`, `AiParams/AoParams.channel_count` — currently empty.

### P3-5. Refresh `docs/pipeline.md` with the recent fixes

**Where:** `docs/pipeline.md`, sections "Outstanding TODO" and "AI half-buffer".

### P3-6. Bench-experiment example script

**Action:** `examples/run_slow_with_modulation.py` — set up a program,
modulation, run `SlowMode`, save HDF5, plot.

### P3-7. `mock_uldaq` logs at INFO on every import

**Where:** `src/pioner/back/mock_uldaq.py:50`

**Action:** drop to DEBUG (or fire once per process), or only WARN when
`PIONER_DEBUG=1`.

### P3-8. Review external reference: NanoCalorimetry (J. Gregoire)

**What:** External nanocalorimetry project at
<https://github.com/johnmgregoire/NanoCalorimetry> — possibly relevant
techniques, calibration algorithms, demodulation choices to compare
against ours.

**Action:** Read README and key modules; note any techniques relevant
to our calibration / demod stack; document findings in
[design_notes.md](docs/design-notes.md) or a comparison sub-doc.

### P3-9. Process IR-branch answers and close merge questions

**What:** [docs/ir-merge-answers.md](docs/ir-merge-answers.md) is the
consolidated Q&A document (questions + answers from the IR-branch
developer) covering hardware topology, calibration procedure, algorithm
choices, dead code, and architectural intent. The five blockers
(A1, A2, B1, D1, G1) are all answered.

**Action:** Walk through each answered Q and update mainline doc / code
where the answer clarifies an assumption (especially A1-A3 hardware
topology, B1-B4 calibration procedure, C1 calcaf_lockin canon, D1
apply_fh_cal canon, G1 singleton intent). File follow-up todos for
newly-revealed issues. Mark the Q&A doc as fully processed when done.

### P3-10. README: `calibration.json` is not "filled in via the GUI" (audit F39, rest)

`README.md:401` says the chip-specific `calibration.json` is "filled in via the
GUI", but the GUI cannot save a calibration today (P1-46, F12). Fix the wording
now or when P1-46 lands. (The `mainWindow` docstring part of F39 is fixed.)

---

## Suggested execution order

1. **P0-3** — settled with the physicist (dimensionless Ihtr is intentional);
   do not touch calibration coefficients without a new SI procedure (P2-21).
2. **P1-26 (high)** — open-source / proprietary code-split proposal. Do the
   boundary mapping early; it constrains where later work lands.
3. **Unified arm/start/stop workflow (P1-17) -- software scope complete
   (2026-06-10).** Persistent ring, DiskRecorder, slow + finite-iso off-ring,
   interruptible run + Stop, temp limits and the segment builder all landed.
   What is left is hardware-gated or deferred (fast off-ring -> P1-28; Tango
   deferred; MonitorAO closed as subsumed; iso-button cosmetic optional).
   - **P1-36 (high, safety)** — chip-presence detection to gate arm/start/stop
     (needs bench confirmation of the probe threshold first); land alongside
     the workflow gating.
   - **P1-46 / P1-48 / P1-50 (front-end audit, high)** -- calibration
     handling, an honest mock/hardware launch, and the processing widget that
     rewrites raw files; answer **I1** (9 V working safe voltage, P1-51)
     before bring-up.
4. **P0-5** — no external trigger on the rig; if AO/AI skew matters, do the
   per-host software offset-trim (not the `EXTTRIGGER` loopback). Related:
   P1-37 fast-jitter mitigation.
5. **P1-24 (medium)** — closed-loop PID control (iso hold is now in place as
   the test bed); iso first.
6. **P1-25 (medium)** — AD595 -> MAX6675 / K-type front-end change (needs EE +
   acquisition-path work; coordinate with P1-27 SPICE model).
7. **P1-6 / P1-11 / P1-14** — robustness cleanups, two or three at a time.
8. **P2-\*** — code-quality round after P0/P1 close.
9. **P3-\*** — last, or piggy-back on each P0/P1 PR.

## Notes

- Run `PYTHONPATH=src .venv/bin/pytest -q` (~80 s) on every change.
- Front-end work is now in scope (the GUI single-window rewrite has landed);
  front items are tagged **(front-end)** below.
- **Do not change hardcoded names/values** (`Uref`) without an explicit user
  request. Heater channel `"ch1"` now goes through
  `pioner.shared.channels.HEATER_AO` for internal references; the wire format
  stays `"ch{N}"`.
- Before any production run, mandatory smoke on real hardware: fast 1 s
  ramp, slow 2 s with modulation, iso 10 s with modulation. Compare
  against reference data from previous experiments.
