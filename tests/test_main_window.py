"""Offscreen GUI regression tests for the single-window front-end (P1-29).

These run Qt under ``QT_QPA_PLATFORM=offscreen`` so they need no display and
no real DAQ. They pin the behaviours that previously only had an ad-hoc manual
smoke:

* A1 -- connect status readout (MOCK vs REAL) + disconnect reset.
* A2 -- connect-failure diagnostics (``_local_connect_error_text`` mapping).
* A3 -- idle-Thtr blanking (the heater-derived readout is only meaningful while
  a drive is active; at idle ``Rhtr = U/i`` blows up, so it must blank).
* Iso Set/Off: eternal hold drives + marks the heater, Off drives 0 V + blanks,
  Off during a run acts as Stop, and a timed program launches the worker and
  resets on completion. Plus the launch-blocking warnings (no backend / rate
  not confirmed).

Backend-dependent GUI logic is exercised with a lightweight fake controller
(records calls, no threads/ring) so the assertions are deterministic; A1 uses a
real ``LocalDeviceController`` on the mock DAQ so the backend label is genuine.
"""

import os

# Must precede any Qt import so the platform plugin is the headless one.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import logging
import threading
import time

import numpy as np
import pandas as pd
import pytest
from silx.gui import qt

import pioner.front.mainWindow as mw
from pioner.back.device_controller import RunResult


@pytest.fixture(scope="session")
def qapp():
    """One offscreen QApplication for the whole module."""
    return qt.QApplication.instance() or qt.QApplication([])


@pytest.fixture
def recorded_errors(monkeypatch):
    """Stub the modal ``ErrorWindow`` (its ``.exec()`` would block the test).

    Returns the list of messages shown so a test can assert a warning fired.
    """
    recs: list = []
    monkeypatch.setattr(mw, "ErrorWindow", lambda *a, **k: recs.append(a[0] if a else ""))
    return recs


def _seed_isolated_settings(root) -> None:
    """Write ``<root>/settings/settings.json`` from the bundled defaults.

    ``CalibrationPath`` is pointed at the absolute bundled default calibration
    so startup is deterministic (no "incorrect calibration file" fallback) and
    never depends on the repo's runtime ``settings/`` files.
    """
    from pioner.shared.constants import (
        DEFAULT_CALIBRATION_FILE_REL_PATH,
        DEFAULT_SETTINGS_FILE_REL_PATH,
    )

    with open(DEFAULT_SETTINGS_FILE_REL_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["ExperimentSettings"]["Paths"]["CalibrationPath"] = DEFAULT_CALIBRATION_FILE_REL_PATH
    os.makedirs(os.path.join(root, "settings"), exist_ok=True)
    with open(os.path.join(root, "settings", "settings.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=4)


@pytest.fixture
def recorded_messages(monkeypatch):
    """Stub the modal ``MessageWindow`` (info pop-ups); returns the texts shown."""
    msgs: list = []
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: msgs.append(a[0] if a else ""))
    return msgs


@pytest.fixture
def window(qapp, recorded_errors, recorded_messages, tmp_path, monkeypatch):
    """A fresh ``mainWindow`` per test; cleaned up regardless of what it did.

    Runs in an isolated working directory: the GUI reads and writes
    cwd-relative ``settings/``, ``data/`` and calibration files (and saves
    ``settings.json`` on close), so running it from the repo root would rewrite
    the repo's tracked runtime files on every test. Every modal dialog is
    stubbed (errors / info recorded, confirmations answered Cancel), so a
    pop-up a test did not expect can never block the suite.
    """
    monkeypatch.chdir(tmp_path)
    _seed_isolated_settings(str(tmp_path))
    monkeypatch.setattr(
        mw, "YesCancelWindow",
        lambda *a, **k: type("Y", (), {"exec": lambda self: mw.qt.QMessageBox.Cancel})(),
    )
    w = mw.mainWindow()
    try:
        yield w
    finally:
        # Null the run handle first so disconnect() never joins a dummy.
        w._run_thread = None
        try:
            w.stop_live_stream()
        except Exception:
            pass
        w._cancel_iso_timer()
        ctrl = w.controller
        if ctrl is not None and hasattr(ctrl, "disconnect"):
            try:
                ctrl.disconnect()
            except Exception:
                pass
        w.controller = None
        w.close()


class FakeController:
    """Minimal DeviceController stand-in: records calls, spawns no threads.

    ``run()`` blocks on a gate the test releases, so a timed-iso run can be
    observed in-flight and then completed deterministically.
    """

    backend_description = "FAKE backend"

    def __init__(self, cal_df=None):
        self.calls: list = []
        self._cal_df = cal_df
        self._gate = threading.Event()
        self.ai_sample_rate = 2000.0
        self.is_holding = False
        self.heater_off_ok = True   # what heater_off() reports
        self.block_run = True       # run() waits on _gate (released by stop_run)
        self.run_result: object = None              # what run() returns
        self.run_error: "BaseException | None" = None  # raised by run() if set

    def arm(self, mode_name, programs_json):
        self.calls.append(("arm", mode_name, json.loads(programs_json)))

    def arm_iso_mode(self, programs_json):
        self.calls.append(("arm", json.loads(programs_json)))

    def start_iso_hold(self):
        self.calls.append(("hold",))
        self.is_holding = True

    def stop_run(self):
        self.calls.append(("stop",))
        self.is_holding = False
        self._gate.set()

    def heater_off(self):
        self.calls.append(("heater_off",))
        self.is_holding = False
        return self.heater_off_ok

    def rate_for_mode(self, mode_name):
        return 2000

    def override_mode_rate(self, mode_name, rate):
        self.calls.append(("rate", mode_name, rate))

    def reset_sample_rate(self):
        self.calls.append(("rate_reset",))

    modulation_error: "Exception | None" = None   # raised by set_modulation if set

    def set_modulation(self, frequency, amplitude, offset):
        if self.modulation_error is not None:
            raise self.modulation_error
        self.calls.append(("modulation", frequency, amplitude, offset))

    def run(self, cal_path=None):
        self.calls.append(("run", cal_path))
        if self.block_run:
            self._gate.wait(5.0)
        if self.run_error is not None:
            raise self.run_error
        return self.run_result

    def calibrate_window(self, data):
        return self._cal_df

    def is_streaming(self):
        return False

    def chip_presence_report(self):
        return {
            "available": True, "channel": 4, "configured_strategy": "band",
            "metrics": {4: {"mean": 0.01, "std": 0.001, "min": 0.0, "max": 0.02, "p2p": 0.02}},
            "verdicts": {
                "band": {"present": True, "reason": "mean in band"},
                "abs_level": {"present": True, "reason": "small"},
                "variance": {"present": True, "reason": "quiet"},
            },
        }

    def disconnect(self):
        self.calls.append(("disconnect",))

    # -- R-correction auto-zero (P1-33) --------------------------------
    _rhcorr_rep = {
        "available": True, "converged": True, "diverged": False,
        "r_op": 40.0, "t_target": 50.0, "n_valid": 1000,
        "corr_old": 0.0, "corr": 10.0, "residual_c": 0.001, "field": "thtrcorr",
    }

    def rhcorr_report(self, window_seconds=1.0):
        return dict(self._rhcorr_rep)

    def apply_rhcorr(self, window_seconds=1.0):
        self.calls.append(("apply_rhcorr",))
        return {**self._rhcorr_rep, "written_to": "settings/calibration.json"}

    def heater_health_report(self, window_seconds=0.5):
        return {"available": True, "verdict": "ok", "r_proxy": 1700.0,
                "n_valid": 500, "broken_threshold": 9000.0,
                "shorted_threshold": 50.0, "reason": ""}


# --- A2: connect-failure diagnostics (pure static mapping) -----------------

@pytest.mark.parametrize("exc, needle", [
    (RuntimeError("No DAQ devices found on the interface"), "No DAQ device found"),
    (RuntimeError("board reports no SINGLE_ENDED channels"), "SINGLE_ENDED"),
    (OSError("libuldaq.so.1: cannot open shared object file"), "libuldaq"),
    (ValueError("something unexpected"), "Local backend failed to start"),
])
def test_local_connect_error_text(exc, needle):
    assert needle in mw.mainWindow._local_connect_error_text(exc)


# --- A1: connect status readout (MOCK vs REAL) -----------------------------

def test_local_mock_connect_sets_status_and_enables(window):
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    assert window.controller is not None
    desc = window.controller.backend_description
    # Label is wired straight from backend_description (the MOCK-vs-REAL signal).
    assert window.sysStatusLabel.text() == f"Connected: {desc}"
    assert "MOCK" in desc  # the test host has no real DAQ
    assert window.experimentBox.isEnabled()
    assert window.controlTab.isEnabled()
    assert window._rate_confirmed


def test_on_while_connected_is_refused(window, recorded_errors):
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    first = window.controller
    assert isinstance(first, mw.LocalDeviceController)
    assert not window.sysOnButton.isEnabled()      # ON only while disconnected
    assert not window.sysNoHardware.isEnabled()    # backend choice fixed
    threads_before = threading.active_count()
    recorded_errors.clear()
    window.set_connection()                        # ON reached anyway
    assert recorded_errors and "Already connected" in recorded_errors[0]
    assert window.controller is first and first.is_connected()
    assert threading.active_count() == threads_before   # no second backend
    window.disconnect()
    assert window.sysOnButton.isEnabled() and window.sysNoHardware.isEnabled()


def test_failed_post_connect_setup_releases_controller(window, recorded_errors, monkeypatch):
    created: list = []
    real_cls = mw.LocalDeviceController

    class SpyController(real_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            created.append(self)

    def boom():
        raise RuntimeError("post-connect failure")

    monkeypatch.setattr(mw, "LocalDeviceController", SpyController)
    monkeypatch.setattr(window, "_after_connect", boom)
    window.sysNoHardware.setChecked(True)
    recorded_errors.clear()
    window.set_connection()
    assert recorded_errors                               # failure reported
    assert window.controller is None
    assert len(created) == 1
    assert not created[0].is_connected()                 # released, not orphaned
    assert window.sysOnButton.isEnabled()


def test_disconnect_resets_status(window):
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    window.disconnect()
    assert window.controller is None
    assert window.sysStatusLabel.text() == "Not connected"
    assert not window.experimentBox.isEnabled()
    assert window._heater_driven is False
    assert window.heaterStateLabel.text() == "---"


# --- A3: idle-Thtr blanking + readout formatting ---------------------------

def test_fmt_blanks_none_and_nan():
    assert mw.mainWindow._fmt(None) == " ---"
    assert mw.mainWindow._fmt(float("nan")) == " ---"
    assert mw.mainWindow._fmt(12.345) == "12.35"


def _cal_df():
    return pd.DataFrame({"Taux": [10.0], "temp": [20.0], "Thtr": [123.0], "temp-hr": [21.0]})


def test_thtr_blanked_when_idle(window):
    window.controller = FakeController(cal_df=_cal_df())
    window._heater_driven = False
    window._update_live_values(np.zeros((4, 6)), 2000.0)
    assert window.thtrValueLabel.text() == " ---"     # heater-derived, idle -> blank
    assert window.ttplValueLabel.text() == "20.00"    # non-heater readouts still show
    assert window.tauxValueLabel.text() == "10.00"


def test_thtr_shown_when_driven(window):
    window.controller = FakeController(cal_df=_cal_df())
    window._heater_driven = True
    window._update_live_values(np.zeros((4, 6)), 2000.0)
    assert window.thtrValueLabel.text() == "123.00"


# --- Iso Set / Off -----------------------------------------------------------

def test_iso_eternal_hold_drives_and_marks(window):
    window.controller = FakeController()
    window._rate_confirmed = True
    window.setInput.setText("1.5")
    window.setDurationInput.setText("")          # empty -> eternal hold
    window.setComboBox.setCurrentText("Voltage")
    window.set_temp_volt()
    assert window._heater_driven is True
    assert ("arm", {"ch1": {"volt": 1.5}}) in window.controller.calls
    assert ("hold",) in window.controller.calls


def test_iso_off_zeroes_and_blanks(window):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window.setInput.setText("1.5")
    window.setDurationInput.setText("")
    window.setComboBox.setCurrentText("Voltage")
    window.set_temp_volt()
    fc.calls.clear()
    window.unset_temp_volt()
    assert window._heater_driven is False
    # Off zeroes AO directly; it must never re-arm a "0 V" iso hold (with AC
    # modulation configured that still drove a clipped half-sine).
    assert fc.calls == [("heater_off",)]
    assert fc.is_holding is False


def test_iso_off_unconfirmed_zero_warns(window, recorded_errors):
    fc = FakeController()
    fc.heater_off_ok = False             # backend could not confirm 0 V
    window.controller = fc
    recorded_errors.clear()
    window.unset_temp_volt()
    assert recorded_errors and "could not be confirmed" in recorded_errors[0]
    # Never a false OFF: the indicator says UNCONFIRMED (red) until a
    # heater-off succeeds.
    assert window.heaterStateLabel.text() == "UNCONFIRMED"
    assert "#D22525" in window.heaterStateLabel.styleSheet()
    fc.heater_off_ok = True
    window.unset_temp_volt()
    assert window.heaterStateLabel.text() == "OFF"


def test_iso_off_on_mock_stops_modulation_and_zeroes(window):
    """End-to-end on the mock DAQ with the default AC modulation (37.5 Hz /
    0.1 V): after Off no AO scan may run and every AO channel must read 0 V."""
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    assert ctrl._settings.modulation.enabled
    window.modeComboBox.setCurrentText("Iso")
    window.apply_sample_rate()                  # confirm the iso rate
    window.setComboBox.setCurrentText("Voltage")
    window.setInput.setText("0.5")
    window.setDurationInput.setText("")         # eternal hold
    window.set_temp_volt()
    shared = ctrl._daq.get_ao_device()._shared  # type: ignore  # mock-only introspection
    assert ctrl.is_holding and shared.ao_buffer is not None
    window.unset_temp_volt()
    assert shared.ao_buffer is None             # modulated scan stopped
    for ch in range(ctrl._settings.ao_params.low_channel,
                    ctrl._settings.ao_params.high_channel + 1):
        assert shared.iso_voltages.get(ch) == 0.0, f"AO ch{ch} not at 0 V"
    assert ctrl.is_holding is False


def test_iso_off_during_run_acts_as_stop(window):
    fc = FakeController()
    window.controller = fc
    window._run_thread = object()        # pretend a finite run is in flight
    window.unset_temp_volt()
    assert ("stop",) in fc.calls
    assert all(c[0] != "arm" for c in fc.calls)   # must NOT re-arm an iso hold
    window._run_thread = None            # so teardown doesn't treat it as live


def test_iso_timed_launches_worker_and_resets_on_finish(window, qapp):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window.setInput.setText("0.5")
    window.setDurationInput.setText("0.05")      # 50 ms timed program
    window.setComboBox.setCurrentText("Voltage")
    window.set_temp_volt()
    # In flight: armed with a time-bounded program and a worker thread running.
    assert window._heater_driven is True
    assert window._run_thread is not None
    arm_calls = [c for c in fc.calls if c[0] == "arm"]
    assert arm_calls == [("arm", {"ch1": {"time": [0, 50], "volt": [0.5, 0.5]}})]
    # Let run() return, then pump the event loop so the finished signal lands.
    fc._gate.set()
    window._run_thread.join(timeout=5.0)
    qapp.processEvents()
    assert window._heater_driven is False        # run end -> heater no longer driven
    assert window._run_thread is None


# --- End-of-run heater state: "hold final value" + indicator ----------------

def _finish_run(window, qapp):
    """Join the worker thread, then deliver its queued finished signal."""
    window._run_thread.join(timeout=5.0)
    qapp.processEvents()


def _done(aborted=False):
    # rows=0 keeps _on_run_finished from reading a result file.
    return RunResult(mode="fast", cal_path="unused.h5", rows=0, aborted=aborted)


def _mark_armed(window):
    """Pretend the selected mode's program was armed (unit tests that exercise
    the run path with a FakeController)."""
    window._armed_mode = window._selected_mode()


@pytest.mark.parametrize("hold, aborted, error, expect_zero", [
    (False, False, None, True),                   # default: completed run ends at 0 V
    (True, False, None, False),                   # hold ticked: final value kept
    (True, True, None, True),                     # aborted: 0 V even with hold ticked
    (True, False, RuntimeError("boom"), True),    # failed: 0 V even with hold ticked
])
def test_run_end_heater_state(window, qapp, hold, aborted, error, expect_zero):
    fc = FakeController()
    fc.block_run = False
    fc.run_result = None if error else _done(aborted=aborted)
    fc.run_error = error
    window.controller = fc
    window.holdFinalValue.setChecked(hold)
    _mark_armed(window)
    window.fh_run()
    _finish_run(window, qapp)
    assert (("heater_off",) in fc.calls) is expect_zero
    assert window._final_value_held is (not expect_zero)
    assert window._heater_driven is (not expect_zero)
    assert window.heaterStateLabel.text() == ("OFF" if expect_zero else "FINAL VALUE")


def test_held_final_value_cleared_by_off(window, qapp):
    fc = FakeController()
    fc.block_run = False
    fc.run_result = _done()
    window.controller = fc
    window.holdFinalValue.setChecked(True)
    _mark_armed(window)
    window.fh_run()
    _finish_run(window, qapp)
    assert window.heaterStateLabel.text() == "FINAL VALUE"
    window.unset_temp_volt()                      # Off ends the held value
    assert ("heater_off",) in fc.calls
    assert window._final_value_held is False
    assert window.heaterStateLabel.text() == "OFF"


def test_run_end_unconfirmed_zero_warns(window, qapp, recorded_errors):
    fc = FakeController()
    fc.block_run = False
    fc.heater_off_ok = False
    fc.run_result = _done()
    window.controller = fc
    recorded_errors.clear()
    _mark_armed(window)
    window.fh_run()
    _finish_run(window, qapp)
    assert any("could not be confirmed" in e for e in recorded_errors)
    assert window.heaterStateLabel.text() == "UNCONFIRMED"


# --- Run outcome reporting: failures, aborts, saved file -----------------------

def _result_file(tmp_path, rows=5):
    """A minimal calibrated result file as read_calibrated_h5 expects."""
    import h5py

    path = tmp_path / "result.h5"
    with h5py.File(path, "w") as f:
        g = f.create_group("data")
        g["time"] = np.arange(rows, dtype=float)
        g["temp"] = np.linspace(20.0, 30.0, rows)
    return str(path)


def _run_with(window, qapp, fc):
    fc.block_run = False
    window.controller = fc
    _mark_armed(window)
    window.fh_run()
    _finish_run(window, qapp)


def test_run_failure_is_reported_with_heater_state(window, qapp, recorded_errors):
    fc = FakeController()
    fc.run_error = RuntimeError("AI scan never reached RUNNING")
    recorded_errors.clear()
    _run_with(window, qapp, fc)
    assert any("The run failed" in e and "AI scan never reached RUNNING" in e
               and "driven to 0 V" in e for e in recorded_errors)
    assert "FAILED" in window.status_label.text()


def test_aborted_run_reports_partial_data_and_path(window, qapp, recorded_messages, tmp_path):
    fc = FakeController()
    path = _result_file(tmp_path)
    fc.run_result = RunResult(mode="slow", cal_path=path, rows=5, aborted=True)
    _run_with(window, qapp, fc)
    assert any("aborted" in m and "5 rows" in m and path in m for m in recorded_messages)
    assert "ABORTED" in window.status_label.text()
    assert window.status_label.toolTip() == path


def test_aborted_run_without_data_is_reported(window, qapp, recorded_messages):
    fc = FakeController()
    fc.run_result = _done(aborted=True)           # rows=0
    _run_with(window, qapp, fc)
    assert any("aborted before any data" in m for m in recorded_messages)


def test_run_without_result_is_reported(window, qapp, recorded_errors):
    fc = FakeController()                         # run() returns None
    recorded_errors.clear()
    _run_with(window, qapp, fc)
    assert any("did not start" in e for e in recorded_errors)


def test_successful_run_shows_saved_file_and_plots(window, qapp, recorded_errors, recorded_messages, tmp_path):
    fc = FakeController()
    path = _result_file(tmp_path)
    fc.run_result = RunResult(mode="fast", cal_path=path, rows=5)
    recorded_errors.clear()
    _run_with(window, qapp, fc)
    assert recorded_errors == [] and recorded_messages == []   # no pop-up on success
    assert "5 rows" in window.status_label.text() and "result.h5" in window.status_label.text()
    assert window.status_label.toolTip() == path
    names = [c.getName() for c in window.resultsDataWidget.resultPlot.getAllCurves()]
    assert "temp" in names


def test_unreadable_result_file_is_reported(window, qapp, recorded_errors, tmp_path):
    bad = tmp_path / "broken.h5"
    bad.write_text("not hdf5")
    fc = FakeController()
    fc.run_result = RunResult(mode="fast", cal_path=str(bad), rows=5)
    recorded_errors.clear()
    _run_with(window, qapp, fc)
    assert any("could not be read" in e and str(bad) in e for e in recorded_errors)


def test_stale_run_outcome_is_ignored(window):
    """An outcome from a worker the GUI no longer tracks (disconnect gave up
    waiting for it) must not touch the current session's state."""
    window.controller = FakeController()
    current_thread = object()
    window._run_thread = current_thread
    window._run_worker = object()                 # the current worker
    window._on_run_finished({"worker": object(), "result": None, "error": None,
                             "held_final": True, "heater_zeroed": None})
    assert window._run_thread is current_thread   # untouched
    assert window._final_value_held is False
    window._run_thread = None                     # so teardown doesn't join it


def test_heater_indicator_tracks_hold(window):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window._refresh_heater_indicator()
    assert window.heaterStateLabel.text() == "OFF"
    window.setComboBox.setCurrentText("Voltage")
    window.setInput.setText("1.0")
    window.setDurationInput.setText("")
    window.set_temp_volt()
    assert window.heaterStateLabel.text() == "HOLD"
    window.unset_temp_volt()
    assert window.heaterStateLabel.text() == "OFF"


def test_connect_drives_known_zero_state(window):
    """Connect drives 0 V so the indicator's OFF is true even if a crashed
    session left the DAC latched."""
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    shared = ctrl._daq.get_ao_device()._shared  # type: ignore  # mock-only introspection
    assert shared.iso_voltages.get(1) == 0.0      # explicitly driven at connect
    assert window.heaterStateLabel.text() == "OFF"


def test_connect_unconfirmed_zero_shows_unconfirmed(window, monkeypatch, recorded_errors):
    """If 0 V cannot be confirmed at connect, the operator is told and the
    indicator never shows OFF."""
    monkeypatch.setattr(mw.LocalDeviceController, "heater_off", lambda self: False)
    window.sysNoHardware.setChecked(True)
    recorded_errors.clear()
    window.set_connection()
    assert isinstance(window.controller, mw.LocalDeviceController)
    assert any("Could not confirm 0 V" in e for e in recorded_errors)
    assert window.heaterStateLabel.text() == "UNCONFIRMED"


@pytest.mark.parametrize("hold", [False, True])
def test_fast_run_end_on_mock_zeroes_unless_hold(window, qapp, hold):
    """End-to-end on the mock: a fast program that ends at 30 C. Without "hold
    final value" the worker drives 0 V after the run; with it, nothing does.
    (The mock reads a stopped scan back as 0 V -- it does not model the real
    DAC latch -- so the evidence is the explicit end-of-run zero write.)"""
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate="1000", target="30")   # 30 ms ramp
    _set_seg_row(window, 1, "iso", dur="0.02")                  # ends at 30 C
    window.fh_arm()
    window.holdFinalValue.setChecked(hold)
    window.fh_run()
    _finish_run(window, qapp)
    assert window._run_thread is None
    shared = ctrl._daq.get_ao_device()._shared  # type: ignore  # mock-only introspection
    if hold:
        assert shared.iso_voltages.get(1) is None          # final value left alone
        assert window.heaterStateLabel.text() == "FINAL VALUE"
    else:
        assert shared.iso_voltages.get(1) == 0.0           # end-of-run heater_off
        assert window.heaterStateLabel.text() == "OFF"


# --- Always-visible HEATER OFF + lock while holding ---------------------------

def _start_fake_hold(window, fc):
    window.controller = fc
    window._rate_confirmed = True
    window.setComboBox.setCurrentText("Voltage")
    window.setInput.setText("1.0")
    window.setDurationInput.setText("")          # eternal hold
    window.set_temp_volt()


def test_hold_locks_mode_arm_start_until_heater_off(window):
    fc = FakeController()
    _start_fake_hold(window, fc)
    assert fc.is_holding
    assert not window.modeComboBox.isEnabled()    # can't leave the iso Off panel
    assert not window.armButton.isEnabled()
    assert not window.startButton.isEnabled()
    assert window.setTempVoltButton.isEnabled()   # re-Set changes the setpoint
    assert window.heaterOffButton.isEnabled()     # always available
    window.heater_off_pressed()
    assert ("heater_off",) in fc.calls
    assert window.modeComboBox.isEnabled()
    assert window.armButton.isEnabled()
    assert window.heaterStateLabel.text() == "OFF"
    assert window._stats.get("heater_off") == 1


def test_heater_off_button_during_run_aborts(window):
    fc = FakeController()
    window.controller = fc
    window._run_thread = object()                 # a run in flight
    window.heater_off_pressed()
    assert ("stop",) in fc.calls
    assert ("heater_off",) not in fc.calls        # the run's abort path zeroes
    window._run_thread = None


def test_heater_off_button_without_backend_warns(window, recorded_errors):
    window.controller = None
    recorded_errors.clear()
    window.heater_off_pressed()
    assert recorded_errors


def test_heater_off_button_enabled_only_while_connected(window):
    assert not window.heaterOffButton.isEnabled()
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    assert window.heaterOffButton.isEnabled()
    window.disconnect()
    assert not window.heaterOffButton.isEnabled()


def test_panels_disabled_when_settings_fail_to_load(qapp, recorded_errors, tmp_path, monkeypatch):
    """A corrupt settings.json falls back to defaults; the panels must still
    start disabled (no backend) instead of exposing actions that crash."""
    monkeypatch.chdir(tmp_path)
    os.makedirs(tmp_path / "settings")
    (tmp_path / "settings" / "settings.json").write_text("{}")
    w = mw.mainWindow()
    try:
        assert any("corrupted" in e for e in recorded_errors)
        assert not w.experimentBox.isEnabled()
        assert not w.controlTab.isEnabled()
        assert not w.heaterOffButton.isEnabled()
    finally:
        w.close()


def test_window_is_collectable_after_close(qapp, recorded_errors, tmp_path, monkeypatch):
    """No signal connection may keep a closed window alive: a lambda slot that
    captured ``self`` once made every window immortal, and the leaked windows
    then re-entered each other's closeEvent through the close-all loop."""
    import gc
    import weakref

    monkeypatch.chdir(tmp_path)
    _seed_isolated_settings(str(tmp_path))
    w = mw.mainWindow()
    ref = weakref.ref(w)
    w.close()
    del w
    gc.collect()
    assert ref() is None


def test_heater_off_button_on_mock_ends_hold_at_zero(window):
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    window.modeComboBox.setCurrentText("Iso")
    window.apply_sample_rate()
    window.setComboBox.setCurrentText("Voltage")
    window.setInput.setText("0.5")
    window.setDurationInput.setText("")
    window.set_temp_volt()
    assert ctrl.is_holding and not window.modeComboBox.isEnabled()
    window.heater_off_pressed()
    shared = ctrl._daq.get_ao_device()._shared  # type: ignore  # mock-only introspection
    assert shared.ao_buffer is None and shared.iso_voltages.get(1) == 0.0
    assert not ctrl.is_holding and window.modeComboBox.isEnabled()


# --- Close: confirm while the heater is busy, then stop + zero ----------------

class _CloseEvent:
    def __init__(self):
        self.ignored = False

    def ignore(self):
        self.ignored = True


def _answer_confirm(monkeypatch, button):
    """Stub YesCancelWindow to answer ``button``; returns the prompts shown."""
    asked: list = []

    def _make(*a, **k):
        asked.append(a[0] if a else "")
        return type("Y", (), {"exec": lambda self: button})()

    monkeypatch.setattr(mw, "YesCancelWindow", _make)
    return asked


def test_close_while_holding_cancel_keeps_running(window, monkeypatch):
    fc = FakeController()
    _start_fake_hold(window, fc)
    asked = _answer_confirm(monkeypatch, mw.qt.QMessageBox.Cancel)
    ev = _CloseEvent()
    window.closeEvent(ev)
    assert asked and "HOLD" in asked[0]
    assert ev.ignored
    assert ("disconnect",) not in fc.calls and window.controller is fc
    assert fc.is_holding


def test_close_while_holding_confirm_stops_and_disconnects(window, monkeypatch):
    fc = FakeController()
    _start_fake_hold(window, fc)
    _answer_confirm(monkeypatch, mw.qt.QMessageBox.Yes)
    ev = _CloseEvent()
    window.closeEvent(ev)
    assert not ev.ignored
    assert ("disconnect",) in fc.calls and window.controller is None


def test_close_when_idle_disconnects_without_prompt(window, monkeypatch):
    fc = FakeController()
    window.controller = fc
    asked = _answer_confirm(monkeypatch, mw.qt.QMessageBox.Cancel)
    window.closeEvent(_CloseEvent())
    assert asked == []
    assert ("disconnect",) in fc.calls and window.controller is None


def test_close_on_mock_during_hold_zeroes_and_releases(window, monkeypatch):
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    window.modeComboBox.setCurrentText("Iso")
    window.apply_sample_rate()
    window.setComboBox.setCurrentText("Voltage")
    window.setInput.setText("0.5")
    window.setDurationInput.setText("")
    window.set_temp_volt()
    shared = ctrl._daq.get_ao_device()._shared  # type: ignore  # mock-only introspection
    _answer_confirm(monkeypatch, mw.qt.QMessageBox.Yes)
    window.closeEvent(_CloseEvent())
    assert not ctrl.is_connected()
    assert shared.ao_buffer is None and shared.iso_voltages.get(1) == 0.0


def test_disconnect_waits_configured_time_for_run(window):
    fc = FakeController()
    window.controller = fc
    gate = threading.Event()
    stuck = threading.Thread(target=gate.wait, args=(5.0,), daemon=True)
    stuck.start()
    window._run_thread = stuck                    # a run that won't finish
    window._ui_settings.run_stop_join_timeout_s = 0.05
    t0 = time.monotonic()
    window.disconnect()
    assert time.monotonic() - t0 < 1.0            # not the 3 s default
    assert ("stop",) in fc.calls and ("disconnect",) in fc.calls
    gate.set()
    stuck.join()


# --- Launch-blocking guardrails ---------------------------------------------

def test_iso_set_without_backend_warns(window, recorded_errors):
    window.controller = None
    recorded_errors.clear()
    window.set_temp_volt()
    assert recorded_errors                       # an ErrorWindow was shown


@pytest.mark.parametrize("dur", ["0", "-5", "0.0001", "nan", "inf", "abc"])
def test_iso_invalid_duration_is_rejected_not_endless(window, recorded_errors, dur):
    """Only an EMPTY duration means an endless hold; "0", negative, sub-ms or
    non-finite input must be rejected, never silently turned into a hold."""
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window.setComboBox.setCurrentText("Voltage")
    window.setInput.setText("1.0")
    window.setDurationInput.setText(dur)
    recorded_errors.clear()
    window.set_temp_volt()
    assert recorded_errors and "positive number of seconds" in recorded_errors[0]
    assert fc.calls == []                         # nothing armed / held / run
    assert window._run_thread is None and not fc.is_holding


def test_iso_set_without_rate_confirmed_warns(window, recorded_errors):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = False
    window.setInput.setText("1.0")
    recorded_errors.clear()
    window.set_temp_volt()
    assert recorded_errors
    assert fc.calls == []                        # nothing armed/driven
    assert window._heater_driven is False


# --- P1-39: segment editor (heat/iso/cool by rate+target) -------------------

def _set_seg_row(window, row, typ, rate="", target="", dur=""):
    window.segmentTable.cellWidget(row, 0).setCurrentText(typ)
    window.segmentTable.item(row, 1).setText(str(rate))
    window.segmentTable.item(row, 2).setText(str(target))
    window.segmentTable.item(row, 3).setText(str(dur))


def test_segment_mode_default_and_toggle_visibility(window):
    # Segments is the default editor; raw points is the hidden fallback.
    assert window._segment_mode() is True
    assert not window.segmentTable.isHidden()
    assert window.experimentTable.isHidden()
    window.rawInputRadio.setChecked(True)
    assert window.segmentTable.isHidden()
    assert not window.experimentTable.isHidden()


def test_segment_widgets_hidden_for_iso(window):
    window.modeComboBox.setCurrentText("Iso")
    assert window.segmentTable.isHidden()
    assert window.segInputRadio.isHidden()
    window.modeComboBox.setCurrentText("Fast")
    assert not window.segmentTable.isHidden()


def test_segment_builder_converts_rate_to_duration(window):
    # heat 0->200 @100 K/s = 2000 ms; iso 1 s; cool 200->0 @100 K/s = 2000 ms.
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate=100, target=200)
    _set_seg_row(window, 1, "iso", dur=1)
    _set_seg_row(window, 2, "cool", rate=100, target=0)
    time_table, temp_table = window._build_tables_from_segments()
    assert time_table.tolist() == [0.0, 2000.0, 3000.0, 5000.0]
    assert temp_table.tolist() == [0.0, 200.0, 200.0, 0.0]


def test_segment_builder_nonzero_start(window):
    # cool 50->20 @10 K/s = 3000 ms, starting from 50 C.
    window.segStartTempInput.setText("50")
    _set_seg_row(window, 0, "cool", rate=10, target=20)
    time_table, temp_table = window._build_tables_from_segments()
    assert time_table.tolist() == [0.0, 3000.0]
    assert temp_table.tolist() == [50.0, 20.0]


@pytest.mark.parametrize("setup", [
    lambda w: _set_seg_row(w, 0, "heat", rate=0, target=100),      # rate <= 0
    lambda w: _set_seg_row(w, 0, "heat", rate="x", target=100),    # non-numeric
    lambda w: _set_seg_row(w, 0, "heat", rate=100, target=0),      # target == start (0)
    lambda w: _set_seg_row(w, 0, "iso", dur="x"),                  # non-numeric dur
    lambda w: None,                                                # no segments
])
def test_segment_builder_invalid_returns_none_with_warning(window, recorded_errors, setup):
    window.segStartTempInput.setText("0")
    setup(window)
    recorded_errors.clear()
    assert window._build_tables_from_segments() is None
    assert recorded_errors


def test_segment_builder_bad_start_temp_warns(window, recorded_errors):
    window.segStartTempInput.setText("abc")
    _set_seg_row(window, 0, "heat", rate=100, target=200)
    recorded_errors.clear()
    assert window._build_tables_from_segments() is None
    assert recorded_errors


def test_segment_builder_delegates_to_core_validation(window, recorded_errors):
    # heat targeting below the current temp is rejected by segments_to_program.
    window.segStartTempInput.setText("100")
    _set_seg_row(window, 0, "heat", rate=10, target=20)   # heat must go up
    recorded_errors.clear()
    assert window._build_tables_from_segments() is None
    assert recorded_errors


def test_fh_arm_segment_mode_arms_converted_program(window):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True            # default mode is Fast
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate=100, target=200)
    _set_seg_row(window, 1, "iso", dur=1)
    _set_seg_row(window, 2, "cool", rate=100, target=0)
    window.fh_arm()
    arm_calls = [c for c in fc.calls if c[0] == "arm"]
    assert len(arm_calls) == 1
    _, mode, program = arm_calls[0]
    assert mode == "fast"
    assert program["ch1"]["time"] == [0.0, 2000.0, 3000.0, 5000.0]
    assert program["ch1"]["temp"] == [0.0, 200.0, 200.0, 0.0]


def test_fh_arm_raw_mode_still_works(window):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window.rawInputRadio.setChecked(True)            # raw points fallback
    window.experimentTimeComboBox.setCurrentIndex(1)  # Time (s) -> ms x1000
    window.experimentTable.item(0, 0).setText("1")    # 1 s
    window.experimentTable.item(0, 1).setText("50")   # 50 C
    window.fh_arm()
    arm_calls = [c for c in fc.calls if c[0] == "arm"]
    assert len(arm_calls) == 1
    _, mode, program = arm_calls[0]
    assert program["ch1"]["time"] == [0.0, 1000.0]
    assert program["ch1"]["temp"] == [0.0, 50.0]


def test_arm_unsafe_voltage_blocks_and_counts(window, recorded_errors):
    """P1-4: when the backend rejects an over-voltage program (SafeVoltageError),
    the GUI shows a pop-up, does not arm, and counts it as a safety event."""
    from pioner.back.modes import SafeVoltageError

    fc = FakeController()

    def _raise_arm(mode_name, programs_json):
        raise SafeVoltageError("heater temperature 999 C exceeds the chip ceiling")

    fc.arm = _raise_arm
    window.controller = fc
    window._rate_confirmed = True
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate=100, target=200)
    recorded_errors.clear()
    window.fh_arm()
    assert recorded_errors and "Unsafe" in recorded_errors[0]
    assert window._stats.get("safe_voltage_blocked") == 1


# --- Start runs exactly the armed program of the selected mode ----------------

def _arm_fast_segments(window, fc):
    window.controller = fc
    window._rate_confirmed = True                 # default mode is Fast
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate="100", target="50")
    window.fh_arm()


def test_start_enabled_only_after_arm_for_selected_mode(window):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window._update_controls()
    assert not window.startButton.isEnabled()     # nothing armed yet
    _arm_fast_segments(window, fc)
    assert window._armed_mode == "fast"
    assert window.startButton.isEnabled()


def test_mode_change_discards_armed_program_and_start_refuses(window, recorded_errors):
    fc = FakeController()
    _arm_fast_segments(window, fc)
    window.modeComboBox.setCurrentText("Slow")
    assert window._armed_mode is None
    assert not window.startButton.isEnabled()
    recorded_errors.clear()
    window.fh_run()                               # reached anyway
    assert recorded_errors and "Arm" in recorded_errors[0]
    assert not any(c[0] == "run" for c in fc.calls) and window._run_thread is None


@pytest.mark.parametrize("change", [
    lambda w: w.segmentTable.item(0, 2).setText("60"),
    lambda w: w.segmentTable.cellWidget(0, 0).setCurrentText("cool"),
    lambda w: w.segStartTempInput.setText("5"),
    lambda w: w.rawInputRadio.setChecked(True),
    lambda w: w.experimentTable.item(0, 1).setText("7"),
    lambda w: w.experimentTimeComboBox.setCurrentIndex(1),
    lambda w: w.experimentTempComboBox.setCurrentIndex(1),
    lambda w: w.apply_sample_rate(),
    lambda w: w.reset_sample_rate(),
])
def test_program_or_rate_change_discards_armed_program(window, change):
    fc = FakeController()
    _arm_fast_segments(window, fc)
    assert window._armed_mode == "fast"
    change(window)
    assert window._armed_mode is None
    assert not window.startButton.isEnabled()


def test_failed_arm_discards_previous_program(window, recorded_errors):
    from pioner.back.modes import SafeVoltageError

    fc = FakeController()
    _arm_fast_segments(window, fc)
    assert window._armed_mode == "fast"

    def _reject(mode_name, programs_json):
        raise SafeVoltageError("too hot")

    fc.arm = _reject
    window.fh_arm()                               # the re-arm fails
    assert window._armed_mode is None             # no fallback to the old program
    assert not window.startButton.isEnabled()


def test_iso_set_discards_armed_ramp_program(window):
    fc = FakeController()
    _arm_fast_segments(window, fc)
    window.setComboBox.setCurrentText("Voltage")
    window.setInput.setText("1.0")
    window.setDurationInput.setText("")
    window.set_temp_volt()
    assert window._armed_mode is None


def test_mock_arm_fast_switch_to_slow_start_refused(window, recorded_errors):
    """The audit scenario end-to-end on the mock: arm Fast, switch to Slow,
    press Start -> nothing runs (it used to run the stale fast program)."""
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate="1000", target="30")
    window.fh_arm()
    assert window._armed_mode == "fast"
    window.modeComboBox.setCurrentText("Slow")
    recorded_errors.clear()
    window.fh_run()
    assert window._run_thread is None
    assert recorded_errors and "No slow program is armed" in recorded_errors[0]


def test_mock_calibration_change_discards_armed_program(window):
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate="1000", target="30")
    window.fh_arm()
    assert window._armed_mode == "fast"
    window.apply_default_calib()                  # T -> V conversion changes
    assert window._armed_mode is None


# --- Per-run result files in the chosen data folder, never overwritten --------

def test_next_data_path_is_unique_and_never_overwrites(window, tmp_path):
    window.settings.data_path = str(tmp_path / "runs")    # created on demand
    window._ui_settings.data_timestamp_format = "fixed"    # force collisions
    first = window._next_data_path("fast")
    assert first == str(tmp_path / "runs" / "pioner_fixed_fast.h5")
    open(first, "w").close()
    assert window._next_data_path("fast") == str(tmp_path / "runs" / "pioner_fixed_fast_1.h5")
    # A streaming run's raw sibling also makes the name taken.
    open(str(tmp_path / "runs" / "pioner_fixed_slow_raw.h5"), "w").close()
    assert window._next_data_path("slow") == str(tmp_path / "runs" / "pioner_fixed_slow_1.h5")


def test_unusable_data_folder_blocks_start(window, recorded_errors, tmp_path):
    blocker = tmp_path / "not_a_folder"
    blocker.write_text("x")                              # a file, not a folder
    window.settings.data_path = str(blocker)
    fc = FakeController()
    fc.block_run = False
    window.controller = fc
    _mark_armed(window)
    recorded_errors.clear()
    window.fh_run()
    assert recorded_errors and "data folder" in recorded_errors[0]
    assert not any(c[0] == "run" for c in fc.calls) and window._run_thread is None


def test_start_passes_a_per_run_path_to_the_backend(window, qapp, tmp_path):
    window.settings.data_path = str(tmp_path / "runs")
    fc = FakeController()
    fc.block_run = False
    fc.run_result = _done()
    window.controller = fc
    _mark_armed(window)
    window.fh_run()
    _finish_run(window, qapp)
    run_calls = [c for c in fc.calls if c[0] == "run"]
    assert len(run_calls) == 1
    path = run_calls[0][1]
    assert os.path.dirname(path) == str(tmp_path / "runs")
    assert os.path.basename(path).startswith("pioner_") and path.endswith("_fast.h5")


def test_data_path_field_is_read_only(window):
    # Only the browse button sets it, so it always shows where runs go.
    assert window.sysDataPathInput.isReadOnly()


def test_mock_two_runs_write_two_files_none_overwritten(window, qapp, tmp_path):
    """End-to-end on the mock: two fast runs -> two result files in the chosen
    folder; the first is not touched by the second, and the legacy fixed
    ./data/exp_data.h5 is never written."""
    runs = tmp_path / "runs"
    window.settings.data_path = str(runs)
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate="1000", target="30")
    window.fh_arm()
    window.fh_run()
    _finish_run(window, qapp)
    first_files = sorted(runs.glob("*.h5"))
    assert len(first_files) == 1
    first_stat = first_files[0].stat()
    window.fh_run()                                      # repeat (still armed)
    _finish_run(window, qapp)
    files = sorted(runs.glob("*.h5"))
    assert len(files) == 2
    assert first_files[0].stat().st_mtime_ns == first_stat.st_mtime_ns
    assert not os.path.exists(os.path.join("data", "exp_data.h5"))
    # The status bar names the file the second run was saved to.
    second = window.status_label.toolTip()
    assert second in {str(f) for f in files} and second != str(first_files[0])


# --- No settings / arming changes while a run or a hold is active -------------

@pytest.mark.parametrize("action", [
    "apply_sample_rate", "reset_sample_rate", "apply_modulation_params",
    "apply_calib", "apply_default_calib", "select_calibration_file",
    "select_data_path", "fh_arm", "set_temp_volt", "rhcorr_autozero",
    "reset_settings",
])
def test_actions_refused_while_running(window, recorded_errors, monkeypatch, action):
    dialogs: list = []
    monkeypatch.setattr(mw.qt.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: dialogs.append("open") or ("", "")))
    monkeypatch.setattr(mw.qt.QFileDialog, "getExistingDirectory",
                        staticmethod(lambda *a, **k: dialogs.append("dir") or ""))
    shown: list = []
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: shown.append(a[0] if a else ""))
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window._run_thread = object()                 # a run in flight
    window._update_controls()
    settings_before = window.settings
    snapshot = (window.settings.modulation_frequency, window.settings.calib_path,
                window.settings.data_path)
    recorded_errors.clear()
    getattr(window, action)()
    assert recorded_errors and "not possible while an experiment is running" in recorded_errors[0]
    assert fc.calls == [] and dialogs == [] and shown == []
    assert window.settings is settings_before
    assert (window.settings.modulation_frequency, window.settings.calib_path,
            window.settings.data_path) == snapshot
    window._run_thread = None


def test_settings_load_refused_while_running(window, recorded_errors, monkeypatch):
    opened: list = []
    monkeypatch.setattr(mw.qt.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: opened.append(1) or ("", "")))
    fc = FakeController()
    window.controller = fc
    window._run_thread = object()
    recorded_errors.clear()
    window.load_settings_from_file(fpath=True)    # config dialog "Load"
    assert recorded_errors and opened == []
    assert window.controller is fc                # not disconnected mid-run
    window._run_thread = None


def test_controls_locked_while_running(window):
    window.controller = FakeController()
    window._rate_confirmed = True
    window._run_thread = object()
    window._update_controls()
    assert not window.experimentBox.isEnabled()   # rate / modulation / calibration / data path
    assert not window.rhcorrButton.isEnabled()
    assert not window.armButton.isEnabled() and not window.setTempVoltButton.isEnabled()
    assert window.heaterOffButton.isEnabled() and window.stopButton.isEnabled()
    window._run_thread = None


def test_hold_locks_settings_but_allows_reset_and_rhcorr(window, recorded_errors, monkeypatch):
    asked = _answer_confirm(monkeypatch, mw.qt.QMessageBox.Cancel)
    fc = FakeController()
    _start_fake_hold(window, fc)
    assert not window.experimentBox.isEnabled()
    assert window.setTempVoltButton.isEnabled() and window.rhcorrButton.isEnabled()
    recorded_errors.clear()
    window.apply_sample_rate()
    assert recorded_errors and "an iso hold is active" in recorded_errors[0]
    fc.calls.clear()
    recorded_errors.clear()
    window.setInput.setText("2.0")
    window.set_temp_volt()                        # re-Set changes the setpoint
    assert ("hold",) in fc.calls and not recorded_errors
    window.rhcorr_autozero()                      # needs a powered heater: allowed
    assert asked                                  # the preview/confirm was shown


def test_mock_settings_locked_during_slow_run(window, qapp, recorded_errors):
    """The audit scenario end-to-end on the mock: during a slow run a rate Apply
    and an Arm are refused -- the back-end rate and mode object stay as they
    were (they used to restart the ring at a new rate / replace the mode)."""
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    window.modeComboBox.setCurrentText("Slow")
    window.apply_sample_rate()
    window.segStartTempInput.setText("0")
    _set_seg_row(window, 0, "heat", rate="10", target="20")    # 2 s ramp
    window.fh_arm()
    window.fh_run()
    time.sleep(0.3)
    qapp.processEvents()
    assert window._run_thread is not None and not window.experimentBox.isEnabled()
    rate_before, mode_before = ctrl.get_sample_rate(), ctrl._mode
    window.scanSampleRateInput.setText("4000")
    recorded_errors.clear()
    window.apply_sample_rate()
    window.fh_arm()
    assert len(recorded_errors) == 2
    assert all("not possible while an experiment is running" in e for e in recorded_errors)
    assert ctrl.get_sample_rate() == rate_before and ctrl._mode is mode_before
    _finish_run(window, qapp)
    assert window._run_thread is None


# --- Apply reaches the back-end and persists (modulation + sample rate) -------

def _saved_settings():
    with open(os.path.join("settings", "settings.json"), encoding="utf-8") as f:
        return json.load(f)["ExperimentSettings"]


def test_modulation_apply_reaches_backend_and_persists(window, recorded_errors):
    fc = FakeController()
    window.controller = fc
    window.freqInput.setText("20")
    window.amplitudeInput.setText("0.05")
    window.offsetInput.setText("0")
    recorded_errors.clear()
    window.apply_modulation_params()
    assert recorded_errors == []
    assert ("modulation", 20.0, 0.05, 0.0) in fc.calls
    assert (window.settings.modulation_frequency, window.settings.modulation_amplitude) == (20.0, 0.05)
    saved = _saved_settings()["Modulation"]
    assert (saved["Frequency"], saved["Amplitude"], saved["Offset"]) == (20.0, 0.05, 0.0)


def test_modulation_apply_rejected_changes_nothing(window, recorded_errors):
    fc = FakeController()
    fc.modulation_error = ValueError("f_mod=1500 Hz is not below the lock-in Nyquist")
    window.controller = fc
    before = (window.settings.modulation_frequency, _saved_settings()["Modulation"])
    window.freqInput.setText("1500")
    recorded_errors.clear()
    window.apply_modulation_params()
    assert recorded_errors and "Nyquist" in recorded_errors[0]
    assert (window.settings.modulation_frequency, _saved_settings()["Modulation"]) == before


def test_modulation_apply_discards_armed_program(window):
    fc = FakeController()
    _arm_fast_segments(window, fc)
    assert window._armed_mode == "fast"
    window.apply_modulation_params()
    assert window._armed_mode is None


def test_mock_modulation_apply_reaches_backend(window, recorded_errors):
    """The audit probe end-to-end: after Apply the back-end modulates at the new
    frequency (it used to keep the value read at connect)."""
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    window.freqInput.setText("20.0")
    recorded_errors.clear()
    window.apply_modulation_params()
    assert recorded_errors == []
    assert ctrl._settings.modulation.frequency == 20.0


def test_connect_pushes_gui_modulation(window):
    window.settings.modulation_frequency = 25.0     # e.g. loaded from another file
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    assert ctrl._settings.modulation.frequency == 25.0


def test_sample_rate_apply_persists_per_mode(window):
    fc = FakeController()
    window.controller = fc
    window.modeComboBox.setCurrentText("Slow")
    window.scanSampleRateInput.setText("4000")
    window.apply_sample_rate()
    assert ("rate", "slow", 4000) in fc.calls
    assert window.settings.sample_rate_by_mode["slow"] == 4000
    assert _saved_settings()["Scan"]["SampleRate"]["Slow"] == 4000


def test_sample_rate_reset_reverts_to_saved_rate(window):
    fc = FakeController()
    window.controller = fc
    window.modeComboBox.setCurrentText("Slow")
    window.scanSampleRateInput.setText("4000")
    window.apply_sample_rate()
    window.scanSampleRateInput.setText("6000")    # edited, not applied
    fc.calls.clear()
    window.reset_sample_rate()
    assert window.scanSampleRateInput.text() == "4000"
    assert fc.calls == [("rate", "slow", 4000)]    # back-end follows the saved value


@pytest.mark.parametrize("widget, text", [
    ("scanSampleRateInput", "166666"),            # was capped at 99999
    ("freqInput", "150.5"),                       # was capped at 99.99
    ("amplitudeInput", "2"),
    ("offsetInput", "0.25"),
])
def test_apply_inputs_accept_valid_values(window, widget, text):
    validator = getattr(window, widget).validator()
    acceptable = getattr(mw.qt.QValidator, "Acceptable")  # enum not in the stubs
    assert validator.validate(text, 0)[0] == acceptable


def test_connect_uses_configured_ring_depth(window):
    window._ui_settings.ring_max_seconds = 3.0
    window.sysNoHardware.setChecked(True)
    window.set_connection()
    ctrl = window.controller
    assert isinstance(ctrl, mw.LocalDeviceController)
    assert ctrl._ring_max_seconds == 3.0          # not the controller's built-in 2 s


def test_check_chip_without_backend_warns(window, recorded_errors):
    window.controller = None
    recorded_errors.clear()
    window.check_chip()
    assert recorded_errors


def test_check_chip_shows_report(window, monkeypatch):
    shown = []
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: shown.append(a[0] if a else ""))
    window.controller = FakeController()
    window.check_chip()
    assert shown
    text = shown[0]
    assert "Chip presence" in text
    assert "band" in text and "abs_level" in text and "variance" in text


def test_check_heater_without_backend_warns(window, recorded_errors):
    window.controller = None
    recorded_errors.clear()
    window.check_heater()
    assert recorded_errors


def test_check_heater_shows_report(window, monkeypatch):
    shown = []
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: shown.append(a[0] if a else ""))
    window.controller = FakeController()
    window.check_heater()
    assert shown and "Heater health" in shown[0] and "OK" in shown[0]
    assert window._stats.get("heater_check") == 1


def test_rhcorr_without_backend_warns(window, recorded_errors):
    window.controller = None
    recorded_errors.clear()
    window.rhcorr_autozero()
    assert recorded_errors


def test_rhcorr_unavailable_shows_reason(window, monkeypatch):
    shown = []
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: shown.append(a[0] if a else ""))
    fc = FakeController()
    fc._rhcorr_rep = {"available": False, "reason": "heater not powered (Rhtr undefined)"}
    window.controller = fc
    window.rhcorr_autozero()
    assert shown and "not powered" in shown[0]
    assert ("apply_rhcorr",) not in fc.calls  # never writes when unavailable


def test_rhcorr_preview_confirm_applies(window, monkeypatch):
    shown = []
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: shown.append(a[0] if a else ""))
    # Operator confirms the write.
    monkeypatch.setattr(
        mw, "YesCancelWindow",
        lambda *a, **k: type("Y", (), {"exec": lambda self: mw.qt.QMessageBox.Yes})(),
    )
    fc = FakeController()
    window.controller = fc
    window.rhcorr_autozero()
    assert ("apply_rhcorr",) in fc.calls
    assert shown and "applied" in shown[-1]
    assert "0" in shown[-1] and "10" in shown[-1]  # corr_old -> corr


def test_rhcorr_preview_cancel_does_not_apply(window, monkeypatch):
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: None)
    # Operator cancels: exec() returns something other than Yes.
    monkeypatch.setattr(
        mw, "YesCancelWindow",
        lambda *a, **k: type("Y", (), {"exec": lambda self: mw.qt.QMessageBox.Cancel})(),
    )
    fc = FakeController()
    window.controller = fc
    window.rhcorr_autozero()
    assert ("apply_rhcorr",) not in fc.calls


def test_rhcorr_diverged_warns_and_does_not_apply(window, monkeypatch):
    shown = []
    monkeypatch.setattr(mw, "MessageWindow", lambda *a, **k: shown.append(a[0] if a else ""))
    fc = FakeController()
    fc._rhcorr_rep = {**FakeController._rhcorr_rep, "diverged": True, "converged": False}
    window.controller = fc
    window.rhcorr_autozero()
    assert shown and "diverged" in shown[0]
    assert ("apply_rhcorr",) not in fc.calls


# --- logging pipeline + session stats (P1-40) -------------------------------

def test_ui_action_logs_info_and_counts(window, caplog):
    # Stop is logged at INFO and tallied regardless of backend state.
    window.controller = None
    with caplog.at_level(logging.INFO, logger="pioner.front.mainWindow"):
        window.fh_stop()
    assert window._stats.get("stop") == 1
    assert any("Stop pressed" in r.message for r in caplog.records)


def test_scope_change_logged_at_debug_not_info(window, caplog):
    # High-frequency UI noise stays at DEBUG so the INFO file is readable.
    with caplog.at_level(logging.INFO, logger="pioner.front.mainWindow"):
        window._on_scope_changed()
    assert not any("Scope controls changed" in r.message for r in caplog.records)
    with caplog.at_level(logging.DEBUG, logger="pioner.front.mainWindow"):
        window._on_scope_changed()
    assert any("Scope controls changed" in r.message for r in caplog.records)


def test_close_logs_session_stats_summary(window, caplog):
    window.fh_stop()  # record one action
    with caplog.at_level(logging.INFO, logger="pioner.front.mainWindow"):
        window.closeEvent(None)
    assert any("session stats:" in r.message and "stop=" in r.message
               for r in caplog.records)


def test_fh_arm_raw_empty_table_warns(window, recorded_errors):
    fc = FakeController()
    window.controller = fc
    window._rate_confirmed = True
    window.rawInputRadio.setChecked(True)        # all raw cells default to "0"
    recorded_errors.clear()
    window.fh_arm()
    assert recorded_errors                        # "Program table is empty"
    assert [c for c in fc.calls if c[0] == "arm"] == []
