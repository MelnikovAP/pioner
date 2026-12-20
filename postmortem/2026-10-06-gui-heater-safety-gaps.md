# GUI heater-safety gaps (front-end audit, F1-F6)

**Date:** 2026-10-06 (found by a front-end code audit + offscreen probes on the
mock DAQ; never observed on hardware -- mock-only development so far)
**Scope:** `front/mainWindow.py`, `front/mainWindowUi.py`,
`back/device_controller.py`, `back/experiment_manager.zero_ao`.
**Impact:** several GUI paths could leave the heater powered, or powered with no
visible way to stop it, while the screen suggested otherwise. The back-end's
own heater-safety rule ("Heater must reach 0 V on Off / disconnect / abort")
was enforced inside the back-end but not always reached from the GUI.

Each finding below is listed with its symptom, the wrong assumption behind it,
how the truth was established, and the fix.

---

## F1 -- iso "Off" did not output 0 V when modulation was configured

**Symptom.** After an eternal iso hold, "Off" left a 0..0.1 V half-sine on the
heater (default modulation 37.5 Hz / 0.1 V), indefinitely, with the controller
still reporting `is_holding == True`. The log showed it on every Off:
`Modulation on ch1 clipped to [0, ...] V: 986/2000 samples out of range
(min=-0.100 V, max=0.100 V)`.

**What was assumed (wrong).** "Off actively drives 0 V": the GUI re-armed an
iso program with `{"ch1": {"volt": 0}}` and started a new hold. That is a
*setpoint* of 0 V, and `IsoMode._build_profiles` adds the configured AC
modulation on top of any setpoint -- then clips the negative half to 0. So the
"off" state was a CONTINUOUS AO scan of a clipped sine. The magnitude scales
with the configured amplitude (small at the 0.1 V default, real heating at a
1-2 V amplitude). A unit test pinned the wrong behaviour (it asserted the
`volt: 0` re-arm).

**How the truth was established.** Offscreen GUI probe on the mock (the clip
warning on every Off), then a direct replay: old Off sequence -> the mock's AO
scan still running, ch1 up to 0.1 V, `is_holding` True; new Off -> no AO scan,
every channel 0.0 V, `is_holding` False.

**Fix.**
* `LocalDeviceController.heater_off()` (new; base-class fallback delegates to
  `stop_run()` for the Tango path): calls `ExperimentManager.zero_ao` -- which
  stops any running AO scan first -- and ends the eternal hold.
* GUI Off (`unset_temp_volt`) -> `_heater_off_now()`: `stop_run()` while a run
  is in flight (the run's own abort path zeroes AO), otherwise `heater_off()`;
  an error pop-up if 0 V could not be confirmed.
* `zero_ao` now attempts every AO channel independently and returns whether all
  succeeded. Previously one `try` wrapped the whole loop, so a failure on ch0
  would have skipped ch1 (the heater) behind it.
* Tests: GUI end-to-end Off on the mock with modulation on (no AO scan, every
  channel 0 V), controller `heater_off` on a modulated hold / at idle / when
  not connected, `zero_ao` per-channel robustness; the old test now asserts Off
  calls `heater_off` and never re-arms.

---

## F2 -- a finished fast/slow run left the heater powered while the GUI looked idle

**Symptom.** A fast/slow program that ended at a non-zero temperature (e.g.
"heat to 200 C" with no cool-down segment) left that final voltage on the DAC
after the run, indefinitely. The GUI then cleared `_heater_driven`, so T htr
showed "---" -- the screen implied the heater was off. The "hold final value"
checkbox in the ramp panel had no handler at all.

**What was assumed (wrong).** That "the run is finished" implies "the heater is
off". The back-end deliberately keeps a completed ramp's final sample on the
DAC ("the ramp table owns the terminal value", documented in README and
asserted by a controller test); only abnormal exits and iso runs end at 0 V.
The GUI was expected to decide -- through the "hold final value" checkbox --
but that decision was never wired.

**How the truth was established.** Code reading of the completion paths
(`finite_scan`: "Normal completion keeps the program's final sample on the
DAC"; slow off-ring: a bare `em.stop_ao()` at the end) plus the dead checkbox
(no references outside the widget list). The mock cannot show the latch (it
reads a stopped scan back as 0 V), so the end-to-end test asserts the explicit
end-of-run zero write instead.

**Fix.**
* "hold final value" is wired: unticked (default) -> the run worker calls
  `heater_off()` right after `run()` returns (on the worker thread, so the
  heater never waits on the GUI event loop); ticked -> a *completed* run keeps
  its final value. Aborted or failed runs end at 0 V regardless.
* A **Heater** indicator (System box) shows `OFF` / `RUN` / `HOLD` /
  `FINAL VALUE`, red while powered; T htr stays visible while the final value is
  held.
* Connect drives 0 V first, so `OFF` is true even if a crashed session left the
  DAC latched.
* An unconfirmed 0 V (any `zero_ao` channel failure) pops an error instead of
  passing silently, and the indicator shows `UNCONFIRMED` (red) instead of
  `OFF` until a heater-off succeeds. The base / Tango `heater_off()` fallback
  (device-side `stop_run` only; nothing zeroes a completed ramp's final value
  there) reports unconfirmed instead of claiming success. (Both found in the
  pre-commit validation pass.)
* Found while validating: a run that `disconnect()` stopped waiting for (3 s
  join) could deliver its outcome after a reconnect and clobber the new
  session's run/heater state; stale outcomes are now ignored.

---

## F3 -- switching mode during an eternal hold hid every stop control

**Symptom.** With an iso hold active, the mode combo stayed enabled. Switching
to Fast/Slow hid the iso panel (and its Off button), while the ramp panel's
Stop was disabled (enabled only for worker runs). The heater stayed powered and
the only way to stop it was the system OFF (disconnect). Arming and starting a
fast run during the hold was also possible, i.e. a second AO scan while the
hold's CONTINUOUS modulation scan was running.

**What was assumed (wrong).** That `_set_running` (worker runs only) covered
every "heater under program control" state. An eternal hold is not a worker
run, so nothing locked the UI around it, and every stop control lived in a
mode-specific panel.

**How the truth was established.** Offscreen probe on the mock: hold -> switch
to Fast -> combo enabled, Off hidden, Stop disabled, `is_holding` still True.

**Fix.**
* An always-visible **HEATER OFF** button in the System box (enabled whenever
  connected, any mode): `stop_run()` while a run is in flight, `heater_off()`
  otherwise.
* `_update_controls()` replaces the scattered enable toggles
  (`_set_running`, per-call `setEnabled`) and derives every launch/stop enable
  state from the session: panels enabled iff connected; a run in flight or an
  eternal hold locks the mode combo, Arm and Start; Set stays enabled during a
  hold (re-Set changes the setpoint).
* Side effect (audit F18): a start where `settings.json` failed to load no
  longer leaves the panels enabled without a backend (where "View calibration"
  crashed on a missing calibration).
* Found while validating: the first version of the lock test passed for the
  wrong reason -- the whole Control tab was disabled, so every child reported
  disabled. Centralising panel enablement in `_update_controls()` made the
  assertions meaningful.

---

## F4 -- closing the window did not stop or zero anything

**Symptom.** `closeEvent` saved settings and closed the windows, but never
stopped a run, ended a hold or disconnected. With a hold active the controller
stayed connected and holding after the window closed (probe on the mock); the
heater was zeroed only by the `atexit` backstop at interpreter exit, which can
race a still-running daemon worker thread that is commanding AO.

**What was assumed (wrong).** That the `atexit` backstop (added in safety
batch 2) made an explicit stop on close unnecessary. It is a last resort for
abnormal exits, not the normal shutdown path.

**How the truth was established.** Offscreen probe: hold -> `window.close()` ->
`controller.is_connected()` and `is_holding` both still True.

**Fix.**
* `closeEvent` calls `disconnect()` (abort run / end hold, AO to 0 V, release
  the DAQ) before saving the settings.
* While the heater is under program control (run / hold / held final value) it
  asks first; **Cancel** (the default button) ignores the close and keeps the
  experiment running.
* `YesCancelWindow` now defaults to Cancel for every confirmation (close during
  a run, calibration overwrite), so Enter cannot confirm by accident.
* The disconnect wait for an aborted run (a hardcoded 3 s) moved to the
  front-end config as `Run.StopJoinTimeoutSeconds` (validated; invalid ->
  default + warning).

---

## F5 -- pressing ON while connected orphaned the live controller

**Symptom.** A second ON built a new `LocalDeviceController` and replaced
`self.controller` without disconnecting the first: the old one stayed connected
with its ring threads running (mock probe: threads 3 -> 5), unreachable from
the GUI. On real hardware the second open would likely fail, leaving the GUI
with no controller at all while the old one could still be holding the heater.
The same orphaning happened when `connect()` or the post-connect setup raised:
the except branch dropped the reference without releasing the half-open device.

**What was assumed (wrong).** That ON is only pressed when disconnected. The ON
button was never disabled while connected (only the backend checkbox was
re-enabled on disconnect, never disabled on connect).

**How the truth was established.** Offscreen probe: two `set_connection()`
calls -> two controller objects, the first still `is_connected()`; code reading
of the `_connect_local` / Tango except branches.

**Fix.**
* `set_connection()` refuses while connected (error pop-up); `_update_controls`
  disables ON and the backend checkbox while connected.
* `_drop_failed_controller()`: a connect whose setup fails is `disconnect()`ed
  (AO zeroed, DAQ / ring / `atexit` hook released) before the reference is
  dropped -- for both the local and the Tango path.

---

## F6 -- an iso duration of "0" or a negative number became an endless hold

**Symptom.** Typing `0` or `-5` in the iso duration field (meant as "no
duration"/a typo) started an **eternal**, unrecorded hold instead of a timed,
recorded run -- the heater stayed powered until Off.

**What was assumed (wrong).** "Duration <= 0" was used as the sentinel for
"hold", so any non-positive number silently fell into the endless branch. The
documented contract (tooltip, README) was "leave empty for an eternal hold".

**How the truth was established.** Offscreen probe: durations `0` and `-5` ->
no worker started, `is_holding` True.

**Fix.** Only an **empty** field means an endless hold. Any other text must be
a finite number of seconds >= 1 ms; `0`, negative, sub-millisecond, `nan`,
`inf` or non-numeric input pops an error and arms nothing.

---

## Lessons

* A "0 V setpoint" is not "off" when the mode layers anything on top of the
  setpoint (modulation, offsets). Off must be a dedicated primitive (`zero_ao`),
  never a program.
* A test that pins an implementation detail ("Off re-arms volt 0") can freeze
  a bug in place; assert the physical outcome (AO state) instead.
* A visible control with no handler ("hold final value") is worse than no
  control: it tells the operator a decision is being honoured.
* "Run finished" and "heater off" are different states; the GUI must show the
  heater state explicitly instead of inferring it.
* Never encode a dangerous default in a numeric sentinel ("<= 0 means hold
  forever"); require the explicit, documented signal (an empty field).
* Every "heater under program control" state (run, hold, held final value)
  needs the same treatment: a visible state, a reachable stop, a lock on
  conflicting actions, and a clean stop on exit.
