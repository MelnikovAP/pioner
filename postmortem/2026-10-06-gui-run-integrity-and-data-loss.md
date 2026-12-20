# GUI run-integrity and data-loss gaps (front-end audit, F7-F11)

**Date:** 2026-10-06 (found by a front-end code audit + offscreen probes on the
mock DAQ; never observed on hardware -- mock-only development so far)
**Scope:** `front/mainWindow.py`, `front/mainWindowUi.py`,
`back/device_controller.py`, `shared/settings.py`.
**Impact:** the GUI could run a different program than the one on screen,
silently overwrite the previous result, change acquisition settings under a
running experiment, hide run failures, and apply modulation settings that never
reached the back-end. Companion write-up to
[2026-10-06-gui-heater-safety-gaps.md](2026-10-06-gui-heater-safety-gaps.md).

Each finding below is listed with its symptom, the wrong assumption behind it,
how the truth was established, and the fix.

---

## F7 -- Start ran the last armed program, not the selected mode

**Symptom.** Arm a Fast program, switch the mode combo to Slow, press Start:
a **fast** run executed (probe: `RunResult.mode == "fast"` with the combo on
"slow"). Start was also enabled before anything was armed, where it silently
did nothing (`run()` returns `None`). Editing the program table after Arm and
pressing Start replayed the old program while the editor showed the new one.

**What was assumed (wrong).** That "Start" means "run what the GUI shows". In
fact `DeviceController.run()` runs whatever the back-end armed last (a mode
stays armed after a run, by design, so a scan can be repeated), and the GUI's
mode-change handler only reset the sample-rate Apply gate (Arm), never Start.

**How the truth was established.** Offscreen probe on the mock (the run above),
then reading `LocalDeviceController.run()` / `BaseMode.is_armed()`.

**Fix.**
* The GUI tracks `_armed_mode` (set only by a successful Arm from the editor).
  Start is enabled -- and `fh_run` proceeds -- only while it equals the
  selected mode.
* Anything that changes what would run discards it: a mode change, any
  program-editor edit (cells, segment types, start T, input mode, units), a
  sample-rate Apply/Reset (an armed profile was built at the old rate; replaying
  it at a new one time-scales the program, ramp rates included), a calibration
  change (the T -> V conversion is baked into the armed AO profile), an iso Set
  (it replaces the back-end's armed mode), a failed re-arm, and disconnect.

**Found while validating -- leaked windows and a close cascade.** The first
version connected the editor signals to lambdas capturing `self`. In the test
process (dozens of windows created and closed) the windows then stayed alive,
and `closeEvent`'s pre-existing "close every top-level widget" loop re-entered
the other live windows' `closeEvent` recursively -- an exponential cascade that
hung the GUI test file. Confirmed by elimination: the same suite with
bound-method slots completes (no window accumulation, at most 3 alive at a
time). The exact retention path is inferred (a standalone one-lambda check did
not reproduce it). Fixes: bound-method slots (`_on_program_edited`) plus a
`closeEvent` guard (`_shut_down`) so each window's shutdown (disconnect + save)
runs once; a regression test asserts a closed window is collectable.

---

## F8 -- every run overwrote `./data/exp_data.h5`; the "Data path" did nothing

**Symptom.** Every GUI run wrote `./data/exp_data.h5` (and `exp_data_raw.h5`),
overwriting the previous result -- one accidental Start destroyed the last
experiment. The "Data path" field and its browse button only changed what was
displayed (and saved to `settings.json`); typing into the field did nothing.

**What was assumed (wrong).** That `DataPath` reached the back-end. It is read
by `FrontSettings` only; `LocalDeviceController.run()` hardcoded
`EXP_DATA_FILE_REL_PATH`. The README even documented the overwrite ("restore
them from git if you clobbered a reference scan").

**How the truth was established.** `grep data_path` (no back-end consumer) and
the mock probe (`RunResult.cal_path == "./data/exp_data.h5"`).

**Fix.**
* `DeviceController.run(cal_path=None)`: the GUI passes a fresh per-run path;
  `None` keeps the legacy fixed path for scripts / tests / Tango.
* `mainWindow._next_data_path`: `<DataPath>/<Data.FileNameTemplate>` with the
  run timestamp and mode (front-end config, validated), creating the folder on
  demand; a collision with an existing file -- or its `_raw` sibling -- gets a
  `_1`, `_2`, ... suffix, so nothing is ever overwritten. An unusable folder
  blocks Start (and a timed iso Set) with an error before anything is armed.
* The data-path field is read-only (only the browse button sets it), so it
  always shows where runs actually go.

**Found while validating -- a repeat run replayed the program at the wrong
rate.** F7 deliberately keeps a program armed after a run (to repeat a scan),
so the F8 end-to-end test ran the same fast program twice. That exposed a
pre-existing back-end bug: after a fast run `run()` restores the 2 kHz monitor
rate, but the armed AO profile was built at 20 kHz, and `finite_scan` plays the
buffer at the **current** rate -- the repeat run replayed the program 10x
slower with a 2 kHz time base (2000 instead of 20000 rows; proven with the
guard neutralised). The reverse direction (a profile played faster than built)
would push ramp rates past the limits validated at arm. Fix:
`LocalDeviceController` records the armed rate and `_restore_armed_rate()`
switches back to it before `run()` and `start_iso_hold()` drive AO (fast still
restores the monitor rate afterwards).

---

## F9 -- settings stayed editable during a run

**Symptom.** During a slow run, sample-rate Apply switched the back-end to a
new rate -- restarting the live ring under the DiskRecorder mid-recording --
and re-enabled Arm and Set; an Arm then replaced the mode object the running
worker was using (probe on the mock). Calibration Apply / browse, modulation
Apply, the data-path browse and the settings dialog's Load (which disconnects
the device) were all reachable mid-run too.

**What was assumed (wrong).** That disabling the launch buttons (Arm / Start /
Set / mode combo) protected a run. The Experiment box was never locked, and
`_set_rate_confirmed(True)` re-enabled Arm and Set regardless of the run state.

**How the truth was established.** Offscreen probe on the mock (rate Apply ->
back-end at 4000 Hz mid-run, Arm/Set enabled, `controller._mode` replaced).

**Fix.**
* `_update_controls()` disables the whole Experiment box (data path,
  calibration, sample rate, modulation) while a run **or** an eternal hold is
  active, R-corr during a run, and keeps Arm / Start locked (F3, F7).
* `_refuse_while_busy()` guards every mutating entry point at method level --
  calibration apply / default / browse, sample-rate Apply / Reset, modulation
  Apply, data-path browse, Arm, settings Load / Reset, iso Set and R-corr during
  a run -- because the non-modal calibration and settings dialogs bypass the
  main window's disabled buttons. A hold still allows re-Set (setpoint change)
  and R-corr (it needs a powered heater).
* Whether the old mid-run rate change also mis-timed the saved file was not
  verified (it can no longer happen).

---

## F10 -- run failures were silent; aborts and the save location unreported

**Symptom.** If `run()` raised (half-buffer overrun, AI scan never RUNNING,
any back-end fail-loud error), the worker only logged it and emitted `None`;
the GUI cleared the result plot and showed nothing. `RunResult.aborted` was
ignored, and the operator was never told where the data was saved.

**What was assumed (wrong).** That the back-end's fail-loud errors reach the
operator. They stopped at the worker thread's `logger.exception`.

**How the truth was established.** Code reading of `_RunWorker.run` /
`_on_run_finished` (the exception swallowed, `RunResult.aborted` unused).

**Fix.** `_on_run_finished` reports every outcome:
* failure -> error pop-up with the back-end message **and** the heater state
  (0 V confirmed / not confirmed / final value held), status bar "FAILED";
* abort -> "partial data (N rows) saved to <path>" (or "aborted before any
  data"), status bar "ABORTED";
* `run()` returned no result -> "did not start (nothing armed)";
* success -> no pop-up; the status bar names the saved file (full path in the
  tooltip, selectable).
* An unreadable result file is reported instead of crashing the slot.
* `MessageWindow` is titled "Information" (was "Sorry...").
* The result-plot decimation (hardcoded 5000) moved to the front-end config as
  `Results.MaxPlotPoints` (validated).
* The GUI test fixture now stubs every modal dialog by default (info recorded,
  confirmations answered Cancel), so an unexpected pop-up fails a test instead
  of hanging the suite.

---

## F11 -- modulation Apply never reached the back-end; rate Apply was never saved

**Symptom.** After Apply the GUI showed 20 Hz while the back-end kept
modulating at 37.5 Hz (probe). The GUI's live U-mod readout demodulated at the
GUI value, so it no longer matched the drive. The change took effect only
after a restart (the back-end reads `settings.json` at connect, and the file
was written only on close). Sample-rate Apply was the reverse: applied live,
never saved, lost on restart. The input validators also blocked valid values
(rates >= 100 kHz, modulation >= 100 Hz).

**What was assumed (wrong).** The module docstring claimed the Modulation block
"feeds `BackSettings.modulation`". It only edited `FrontSettings`.

**How the truth was established.** Probe (`settings.modulation_frequency`
20.0 vs `controller._settings.modulation.frequency` 37.5) + `grep` (no setter
between GUI and back-end).

**Fix.**
* `DeviceController.set_modulation()`; the local back-end validates
  (finite, >= 0, Nyquist against every per-mode rate, `offset + amplitude`
  within `safe_voltage`) and applies all-or-nothing, preserving the P1-34
  measured-reference opt-in; the Tango base raises `NotImplementedError`.
* GUI Apply: back-end first, then `FrontSettings` + an immediate save of
  `settings.json`; any armed program is discarded (slow bakes the modulation
  in at arm). Connect pushes the GUI's modulation too.
* Sample-rate Apply saves the per-mode rate (`FrontSettings.
  set_mode_sample_rate`, the capitalized on-disk map); Reset reverts an
  unapplied edit to the saved rate on screen and on the back-end, so screen,
  back-end and file agree.
* The rate / modulation inputs got format-only validators; the physical limits
  are enforced on Apply by the back-end.

---

## Lessons

* "What runs" must be derived from the same state the operator sees; any
  hidden server-side state (the last armed program) needs a GUI-side guard.
* Avoid lambda slots that capture the widget; use bound methods.
* A program is only meaningful at the rate it was built for; enforce that at
  the layer that plays it (the controller), not only in the GUI.
* "Apply" must mean applied *and* persisted, with one source of truth for
  screen, back-end and file; validate before changing anything.
