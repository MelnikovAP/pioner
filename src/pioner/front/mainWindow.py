"""Main window of the PIONER GUI.

Mode selection (``modeComboBox``: Fast / Slow / Iso) drives the unified
``DeviceController.arm(mode_name, programs_json)`` / ``run`` pair. Fast and
slow share the ramp-table editor (``fh_arm`` / ``fh_run``); slow layers AC
modulation on top in the backend, configured from the Modulation block
(Frequency / Amplitude / Offset), whose Apply pushes it into the running
backend (``DeviceController.set_modulation`` -> ``BackSettings.modulation``,
read by :class:`pioner.back.modes.SlowMode` at arm) and persists it to
``settings.json``. Iso uses the Set/Off controls
(``set_temp_volt`` / ``unset_temp_volt``) for static set-and-hold; the
backend streams it live against the persistent ring buffer.

Not wired here yet: a dedicated CalibrationMode (todo P1-22) -- calibration
today is the separate ``calibWindow`` file-apply flow, not a run mode.
"""

import json
import logging
import math
import os
import shutil
import threading
from datetime import datetime
from typing import Any, Optional

import numpy as np
import pandas as pd
from silx.gui import qt

from pioner.back.device_controller import (
    DeviceController,
    LocalDeviceController,
    TangoDeviceController,
)
from pioner.back.modes import SafeVoltageError, read_calibrated_h5, segments_to_program
from pioner.front.calibWindow import *
from pioner.front.configWindow import *
from pioner.front.mainWindowUi import mainWindowUi
from pioner.front.messageWindows import *
from pioner.front.scope_controls import ScopeControls, downsample_for_display
from pioner.shared.channels import HEATER_AO
from pioner.shared.constants import *
from pioner.shared.modulation import fft_demodulate
from pioner.shared import session_stats as stats
from pioner.shared.session_stats import SessionStats
from pioner.shared.settings import BackSettings, FrontSettings, UISettings
from pioner.shared.utils import Dict2Class


logger = logging.getLogger(__name__)


class _RunWorker(qt.QObject):
    """Runs ``DeviceController.run()`` off the GUI thread (P1-17 step 7).

    ``run()`` can block for the whole experiment (slow / finite-iso last minutes
    to hours); doing it on a worker keeps the GUI responsive and lets Stop fire
    mid-run. The ``finished`` signal carries an outcome dict back to the main
    thread (queued connection):

    * ``result`` -- the ``RunResult`` (or ``None``);
    * ``error`` -- ``"Type: message"`` if ``run()`` raised, else ``None``;
    * ``held_final`` -- True if the program's final value was deliberately left
      on the DAC ("hold final value" ticked and the run completed);
    * ``heater_zeroed`` -- result of the end-of-run ``heater_off()`` (True /
      False), ``None`` when the final value is held;
    * ``worker`` -- this worker, so the GUI can ignore a stale outcome (a run
      that ``disconnect()`` stopped waiting for).
    """

    finished = qt.Signal(object)

    def __init__(self, controller, cal_path: Optional[str] = None,
                 hold_final_value: bool = False):
        super().__init__()
        self._controller = controller
        self._cal_path = cal_path  # per-run result file (None: legacy fixed path)
        self._hold_final_value = bool(hold_final_value)

    def run(self):
        outcome = {"worker": self, "result": None, "error": None,
                   "held_final": False, "heater_zeroed": None}
        completed = False
        try:
            outcome["result"] = self._controller.run(self._cal_path)
            completed = True
        except Exception as exc:
            logger.exception("Experiment run failed on the worker thread")
            outcome["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            # A completed fast/slow ramp leaves its final sample on the DAC (the
            # back-end lets the ramp table own the terminal value). Unless the
            # operator ticked "hold final value", end at 0 V -- here on the
            # worker, right after run() returns, so the heater never waits on
            # the GUI event loop. Failed / aborted runs end at 0 V regardless.
            result = outcome["result"]
            aborted = bool(getattr(result, "aborted", False))
            if completed and result is not None and not aborted and self._hold_final_value:
                outcome["held_final"] = True
            else:
                try:
                    outcome["heater_zeroed"] = bool(self._controller.heater_off())
                except Exception:
                    logger.exception("End-of-run heater off failed")
                    outcome["heater_zeroed"] = False
        self.finished.emit(outcome)


def _relative_if_under_cwd(path: str) -> str:
    """Return ``path`` as a './'-prefixed relative path if it sits under cwd,
    otherwise the absolute form. Keeps settings.json portable across machines
    when paths point inside the project tree."""
    abs_path = os.path.abspath(path)
    cwd = os.path.abspath(os.getcwd())
    try:
        rel = os.path.relpath(abs_path, cwd)
    except ValueError:
        return abs_path
    if rel.startswith(".."):
        return abs_path
    return os.path.join(".", rel)


class mainWindow(mainWindowUi):
    def __init__(self, parent=None):
        super(mainWindow, self).__init__(parent)

        # Backend handle. ``None`` until ``set_connection`` builds either a
        # LocalDeviceController (in-process DAQ / mock) or a
        # TangoDeviceController (legacy network path). Runtime ``None``
        # checks guard every call site that needs the wire.
        self.controller: Optional[DeviceController] = None
        # True while the operator has commanded a sustained heater drive (iso
        # Set / hold). The live Thtr readout is only meaningful while a drive is
        # active; at idle the heater-current proxy is ~0 so Rhtr=U/i blows up
        # (the ~-1071 sentinel, todo P0-3), hence Thtr is blanked unless this
        # is set. With the iso-hold rewire (P1-5) a hold genuinely sustains AO,
        # so a live tick now does coincide with a real drive.
        self._heater_driven: bool = False
        # Single-shot timer for a timed iso program (auto-Off after N seconds).
        self._iso_timer: Optional[Any] = None
        # Apply gate (P1-31): changing the mode moves the per-mode sample rate
        # into an unconfirmed state; the experiment-launch buttons stay disabled
        # until the operator presses Apply (or Reset) to confirm it.
        self._rate_confirmed: bool = True
        # Mode of the ramp program last armed successfully from the editor, or
        # None. Start runs only while this equals the selected mode; anything
        # that changes what would run (mode, program edit, rate, calibration,
        # an iso Set) discards it, so Start always runs what the editor shows.
        self._armed_mode: Optional[str] = None
        # Background experiment run (P1-17 step 7): fast/slow/iso runs execute on
        # a worker thread so the GUI stays responsive (and Stop works) for the
        # whole duration instead of freezing inside a blocking run().
        self._run_thread: Optional[Any] = None
        self._run_worker: Optional[Any] = None
        # True after a completed fast/slow run whose final program value was
        # deliberately left on the DAC ("hold final value" ticked): the heater
        # is still powered until Off / HEATER OFF / disconnect.
        self._final_value_held: bool = False
        # True after a heater_off() (connect / Off / HEATER OFF / end of run)
        # could not confirm 0 V: the indicator must not claim OFF then.
        self._zero_unconfirmed: bool = False
        # Set once closeEvent has stopped everything and saved the settings, so
        # a re-entrant close (the close-all loop) does not repeat the shutdown.
        self._shut_down: bool = False
        # Lightweight per-session action tally; summary logged on close (P1-40).
        self._stats = SessionStats()
        # Front-end config (ui_settings.json). Loaded before preload_settings,
        # whose disconnect() already reads it (run-stop join timeout).
        self._ui_settings = UISettings(self._pick_ui_settings_path())
        self.preload_settings()

        self.sysOnButton.clicked.connect(self.sysOnButtonPressed)
        self.sysOffButton.clicked.connect(self.disconnect)
        self.sysDataPathButton.clicked.connect(self.select_data_path)
        self.sysSetupButton.clicked.connect(self.show_help)
        self.checkChipButton.clicked.connect(self.check_chip)
        self.rhcorrButton.clicked.connect(self.rhcorr_autozero)
        self.checkHeaterButton.clicked.connect(self.check_heater)
        self.heaterOffButton.clicked.connect(self.heater_off_pressed)

        self.calibPathButton.clicked.connect(self.select_calibration_file)
        self.calibViewButton.clicked.connect(self.view_calibraton_info)
        self.calibApplyButton.clicked.connect(self.apply_calib)

        self.applyScanSampleRateButton.clicked.connect(self.apply_sample_rate)
        self.resetScanSampleRateButton.clicked.connect(self.reset_sample_rate)

        self.applyModulationParamsButton.clicked.connect(self.apply_modulation_params)
        self.resetModulationParamsButton.clicked.connect(self.reset_modulation_params)

        self.armButton.clicked.connect(self.fh_arm)
        self.startButton.clicked.connect(self.fh_run)
        self.stopButton.clicked.connect(self.fh_stop)
        self.stopButton.setEnabled(False)  # enabled only while a run is in flight

        self.setTempVoltButton.clicked.connect(self.set_temp_volt)
        self.unsetTempVoltButton.clicked.connect(self.unset_temp_volt)

        self.segInputRadio.toggled.connect(self._on_program_input_mode_changed)
        self.modeComboBox.currentIndexChanged.connect(self._on_mode_changed)
        self._on_mode_changed()  # apply initial visibility (Fast + segment editor)

        # Any edit of the program -- or of how it is interpreted -- discards
        # the armed program, so Start can only run what the editor shows.
        # (Bound method, not lambdas: PyQt holds a lambda strongly through the
        # C++ side, and one capturing ``self`` would make the window immortal.)
        self.experimentTable.itemChanged.connect(self._on_program_edited)
        self.segmentTable.itemChanged.connect(self._on_program_edited)
        for row in range(self.segmentTable.rowCount()):
            combo = self.segmentTable.cellWidget(row, 0)
            if isinstance(combo, qt.QComboBox):
                combo.currentIndexChanged.connect(self._on_program_edited)
        self.segStartTempInput.textChanged.connect(self._on_program_edited)
        self.experimentTimeComboBox.currentIndexChanged.connect(self._on_program_edited)
        self.experimentTempComboBox.currentIndexChanged.connect(self._on_program_edited)

# for debugging
        self.terror0Button.clicked.connect(self.print_debug)

        self._init_live_stream()
        # Derive the initial enable state from the session state (also covers
        # a start where the settings failed to load and disconnect() never ran).
        self._update_controls()

    # ===================================
    # Live streaming (Signals tab)
    # ===================================
    @staticmethod
    def _pick_ui_settings_path() -> str:
        if os.path.exists(UI_SETTINGS_FILE_REL_PATH):
            return UI_SETTINGS_FILE_REL_PATH
        return DEFAULT_UI_SETTINGS_FILE_REL_PATH

    def _init_live_stream(self):
        """Set up the Signals-tab scope controls + refresh timer.

        Layout is left to mainWindowUi; we only append a compact scope
        control strip under the existing (previously unused) signalsPlot.
        ``self._ui_settings`` is loaded at the top of ``__init__``.
        """
        self.scopeControls = ScopeControls(self._ui_settings, self)
        # signalsTab's layout is set in mainWindowUi (setLayout), so it is
        # never None here; assert for the type-checker and fail loud if the
        # Ui is ever changed to drop it.
        signals_layout = self.signalsTab.layout()
        assert signals_layout is not None, "signalsTab has no layout (mainWindowUi)"
        signals_layout.addWidget(self.scopeControls)
        self.scopeControls.changed.connect(self._on_scope_changed)
        self._apply_signal_plot_limits()

        self._live_timer = qt.QTimer(self)
        self._live_timer.setInterval(self._ui_settings.refresh_interval_ms)
        self._live_timer.timeout.connect(self._live_tick)

    def _apply_signal_plot_limits(self):
        plot = self.signalsPlot.resultPlot
        x_scale = self.scopeControls.x_scale_seconds()
        y_span = self.scopeControls.y_span_volts()
        midpoint = (self._ui_settings.y_min + self._ui_settings.y_max) / 2.0
        plot.getXAxis().setLimits(0.0, x_scale)
        plot.getYAxis().setLimits(midpoint - y_span / 2.0, midpoint + y_span / 2.0)

    def _on_scope_changed(self):
        logger.debug("Scope controls changed")
        # Drop curves for channels the operator just disabled.
        for ch_idx, label in self._ui_settings.channel_labels.items():
            if not self.scopeControls.channel_enabled(ch_idx):
                self.signalsPlot.resultPlot.removeCurve(label)
        self._apply_signal_plot_limits()

    def start_live_stream(self):
        if self.controller is None or not self.controller.is_streaming():
            return
        self.controlTabsWidget.setCurrentIndex(0)  # show Signals tab
        self._live_timer.start()

    def stop_live_stream(self):
        if hasattr(self, "_live_timer"):
            self._live_timer.stop()

    def _live_tick(self):
        if self.controller is None:
            return
        sample_rate = self.controller.ai_sample_rate
        if sample_rate <= 0:
            return
        x_scale = self.scopeControls.x_scale_seconds()
        x_shift = self.scopeControls.x_shift_seconds()
        window_samples = int(round(x_scale * sample_rate))
        shift_samples = int(round(x_shift * sample_rate))
        data = self.controller.peek_last(window_samples + shift_samples)
        if data.size == 0:
            return
        if shift_samples > 0 and data.shape[0] > shift_samples:
            data = data[:-shift_samples]
        if data.size == 0:
            return
        self._draw_live_signals(data, sample_rate)
        self._update_live_values(data, sample_rate)

    def _draw_live_signals(self, data, sample_rate):
        display = downsample_for_display(data, self._ui_settings.max_plot_points)
        n = display.shape[0]
        dt = data.shape[0] / sample_rate / max(n, 1)
        x = np.arange(n) * dt
        for ch_idx in sorted(self._ui_settings.channel_labels):
            if not self.scopeControls.channel_enabled(ch_idx):
                continue
            if ch_idx >= display.shape[1]:
                continue
            self.signalsPlot.resultPlot.addCurve(
                x, display[:, ch_idx],
                legend=self._ui_settings.channel_labels[ch_idx],
                color=self._ui_settings.channel_colors.get(ch_idx, "#000000"),
                resetzoom=False,
            )

    def _update_live_values(self, data, sample_rate):
        # Engineering-unit readout via the controller's calibration.
        calibrate = getattr(self.controller, "calibrate_window", None)
        if calibrate is not None:
            try:
                cal = calibrate(data)
            except Exception:
                cal = None
            if cal is not None and not cal.empty:
                last = cal.iloc[-1]
                self.tauxValueLabel.setText(self._fmt(last.get("Taux")))
                self.ttplValueLabel.setText(self._fmt(last.get("temp")))
                # Thtr is heater-derived (Rhtr = U/i); only meaningful while a
                # drive is active. During an iso hold the AO genuinely sustains
                # the heater, so show it; at idle i ~ 0 makes Rhtr blow up to
                # the ~-1071 sentinel (todo P0-3), so blank it.
                thtr = last.get("Thtr") if self._heater_driven else None
                self.thtrValueLabel.setText(self._fmt(thtr))
                self.thtrdynValueLabel.setText(self._fmt(last.get("temp-hr")))

        # Modulation frequency + Umod amplitude via FFT demod.
        freq = float(self.settings.modulation_frequency)
        self.frequencyValueLabel.setText(f"{freq:.1f}")
        if freq > 0 and data.shape[1] >= 2:
            samples_per_period = sample_rate / freq
            if data.shape[0] >= int(samples_per_period):
                try:
                    result = fft_demodulate(
                        data[:, 1], sample_rate=sample_rate,
                        frequency=freq, harmonics=(1,),
                    )
                    self.umodhtrValueLabel.setText(
                        f"{result.fundamental.amplitude * 1000.0:.3f}")
                except ValueError:
                    pass

    @staticmethod
    def _fmt(value) -> str:
        if value is None or (isinstance(value, float) and np.isnan(value)):
            return " ---"
        return f"{float(value):.2f}"

    def _heater_state_text(self) -> str:
        """Heater drive state for the always-visible indicator."""
        if self.controller is None:
            return "---"
        if self._run_thread is not None:
            return "RUN"
        if getattr(self.controller, "is_holding", False):
            return "HOLD"
        if self._final_value_held:
            return "FINAL VALUE"
        if self._zero_unconfirmed:
            return "UNCONFIRMED"
        return "OFF"

    def _refresh_heater_indicator(self) -> None:
        """Show whether the heater is powered (red while driven or unknown)."""
        text = self._heater_state_text()
        if text == "UNCONFIRMED":
            tip = ("0 V could not be confirmed on every AO channel: press HEATER "
                   "OFF again or OFF (disconnect), and check the rig.")
        elif text in ("RUN", "HOLD", "FINAL VALUE"):
            tip = "Heater powered: press Off / Stop (or disconnect) to drive 0 V."
        else:
            tip = "Heater not driven by the program."
        alarm = text in ("RUN", "HOLD", "FINAL VALUE", "UNCONFIRMED")
        self.heaterStateLabel.setText(text)
        self.heaterStateLabel.setStyleSheet(
            "font-weight: bold; color: #D22525;" if alarm else "font-weight: bold;"
        )
        self.heaterStateLabel.setToolTip(tip)

    def print_debug(self):
        logger.debug("Debug button pressed")
        print(self.settings.sample_rate)
        calibration = getattr(self, "calibration", None)
        print(calibration.comment if calibration is not None else "no calibration loaded")
# end for debugging
    
    def sysOnButtonPressed(self):
        self.set_connection()

    def set_connection(self):
        # Backend choice: the "run without hardware" checkbox selects the
        # in-process LocalDeviceController, which talks to the real MCC
        # board when present and the pure-Python mock otherwise (see
        # ``mock_uldaq.DAQ_AVAILABLE``). Unchecked selects the legacy Tango
        # network path. Either way the GUI only sees a DeviceController.
        logger.info("Connect pressed (run_without_hardware=%s)",
                    self.sysNoHardware.isChecked())
        if self.controller is not None:
            # A second connect would build a new controller and orphan the
            # live one (DAQ handle, ring thread, possibly a powered heater) --
            # the GUI could then no longer stop it.
            logger.warning("Connect pressed while already connected; ignored")
            ErrorWindow("Already connected.\nPress OFF to disconnect before reconnecting.")
            return
        if self.sysNoHardware.isChecked():
            self._connect_local()
            return
        controller = None
        try:
            controller = TangoDeviceController(self.settings)
            self.controller = controller
            controller.connect()
            self._after_connect()
        except Exception:
            error_text = ("No connection to the device or\nTANGO module not found!\n"
                          "Falling back to local (mock) mode.")
            ErrorWindow(error_text)
            self._drop_failed_controller(controller)
            self.run_no_hardware()

    def _connect_local(self):
        """Open the in-process backend (real DAQ if present, else mock)."""
        controller = None
        try:
            back_settings = BackSettings(os.path.abspath(SETTINGS_FILE_REL_PATH))
            controller = LocalDeviceController(
                back_settings,
                calibration_path=self.settings.calib_path,
                # Live-ring depth from the front-end config (it used to fall
                # back to the controller's built-in 2 s while the scope
                # controls assumed Ring.MaxSeconds).
                ring_max_seconds=self._ui_settings.ring_max_seconds,
            )
            self.controller = controller
            controller.connect()
            self._after_connect()
            self.start_live_stream()
        except Exception as exc:
            ErrorWindow(self._local_connect_error_text(exc))
            logger.exception("Local backend failed to start")
            self._drop_failed_controller(controller)
            self.sysStatusLabel.setText("Connection failed")

    def _drop_failed_controller(self, controller) -> None:
        """Release a controller whose connect / post-connect setup failed.

        ``disconnect()`` zeroes AO and closes whatever part of the device did
        open; dropping the reference alone would orphan a half-open DAQ handle,
        ring thread and ``atexit`` hook that the GUI could no longer reach.
        """
        if controller is not None:
            try:
                controller.disconnect()
            except Exception:
                logger.exception("Releasing a failed connection failed")
        self.controller = None
        self._update_controls()

    @staticmethod
    def _local_connect_error_text(exc: Exception) -> str:
        """Map a connect failure to an actionable message for the operator.

        Message-mapping only -- the underlying exceptions are raised by the
        backend (``daq_device.py`` / ``ai_device.py``); we just translate the
        common real-hardware failure modes into something the operator can act
        on instead of the raw text.
        """
        msg = str(exc)
        if isinstance(exc, RuntimeError) and "No DAQ devices found" in msg:
            return ("No DAQ device found on the configured interface.\n"
                    "Check the USB cable / power and that the board enumerates "
                    "(MCC USB-2637), then press ON again.")
        if isinstance(exc, RuntimeError) and "SINGLE_ENDED" in msg:
            return ("The connected board reports no SINGLE_ENDED channels.\n"
                    "PIONER expects an MCC USB-2637; verify the hardware model "
                    "and the AI input-mode / range configuration.")
        if isinstance(exc, OSError):
            return ("Failed to load the uldaq driver library (libuldaq).\n"
                    "Install libuldaq and reinstall with the [hardware] extra, "
                    f"or run with the mock backend.\n\nDetails: {msg}")
        return f"Local backend failed to start:\n{msg}"

    def _after_connect(self):
        """Shared post-connect setup for both backends."""
        if self.settings.calib_path == DEFAULT_CALIBRATION_FILE_REL_PATH:
            self.apply_default_calib()
        else:
            self.apply_calib()
        if self.controller is not None:
            # Start from a known heater state: a crashed previous session could
            # have left the DAC latched, and the heater indicator must not show
            # OFF unless 0 V was actually driven.
            self._zero_unconfirmed = not self.controller.heater_off()
            if self._zero_unconfirmed:
                ErrorWindow(
                    "Could not confirm 0 V on every AO channel at connect "
                    "(see the log).\nCheck the rig before running."
                )
            self._final_value_held = False
            self._heater_driven = False
            # The GUI's modulation (persisted on Apply) is the source of truth;
            # push it so e.g. a settings file loaded this session applies too.
            try:
                self.controller.set_modulation(
                    self.settings.modulation_frequency,
                    self.settings.modulation_amplitude,
                    self.settings.modulation_offset,
                )
            except NotImplementedError:
                pass  # e.g. the legacy Tango server owns its modulation
            except ValueError as exc:
                ErrorWindow("The modulation in the settings was not applied:\n"
                            f"{exc}\nFix it in the Modulation block and press Apply.")
            # Idle monitor runs at the default rate; show the selected mode's
            # configured rate in the field and treat the loaded config as
            # confirmed (P1-31 Apply gate).
            self.controller.set_sample_rate(self.settings.sample_rate)
            self.scanSampleRateInput.setText(str(self.controller.rate_for_mode(self._selected_mode())))
            self._set_rate_confirmed(True)
            # Surface real-vs-mock so the operator is never guessing which
            # backend actually bound (the "run without hardware" checkbox only
            # picks Local vs Tango). backend_description is defined on every
            # DeviceController; getattr keeps this safe if that ever changes.
            desc = getattr(self.controller, "backend_description",
                           type(self.controller).__name__)
            self.sysStatusLabel.setText(f"Connected: {desc}")
            logger.info("Connected backend: %s", desc)
            self._stats.record(stats.CONNECT)
        self._update_controls()

    def disconnect(self):
        logger.info("Disconnect pressed")
        self.stop_live_stream()
        self._cancel_iso_timer()
        # Abort an in-flight run before tearing down the controller, so the
        # worker stops cleanly (heater zeroed, partial finalised) rather than
        # erroring on a half-disconnected backend (P1-17 step 7b).
        if self._run_thread is not None and self.controller is not None:
            self.controller.stop_run()
            self._run_thread.join(timeout=self._ui_settings.run_stop_join_timeout_s)
            self._run_thread = None
            self._run_worker = None
        self._heater_driven = False
        self._final_value_held = False  # controller.disconnect() zeroes AO
        self._zero_unconfirmed = False  # no backend -> the indicator shows "---"
        self._armed_mode = None          # the backend (and its armed mode) goes away
        if self.controller is not None:
            self.controller.disconnect()
            self.controller = None
        self.sysStatusLabel.setText("Not connected")
        self._update_controls()  # panels disabled, ON re-enabled
    
    def select_data_path(self):
        if self._refuse_while_busy("Changing the data path"):
            return
        dpath = qt.QFileDialog.getExistingDirectory(self, "Choose folder to save experiment files", \
                                                    None, qt.QFileDialog.ShowDirsOnly)
        if dpath:
            dpath += '/'
            # Prefer relative-to-cwd so settings.json stays portable across
            # checkouts; fall back to absolute when the choice is outside cwd.
            self.settings.data_path = _relative_if_under_cwd(dpath)
            self.sysDataPathInput.setText(self.settings.data_path)
            logger.info("Data path set: %s", self.settings.data_path)
        self.sysDataPathInput.setCursorPosition(0)

    def show_help(self):
        logger.debug("Setup/help dialog opened")
        self.configWindow = configWindow(parent=self)
        self.configWindow.show()

    def check_chip(self):
        """Show the read-only chip-presence report (P1-36).

        Drives no AO -- it just inspects the live AI window. Used on the bench
        (chip in vs out) to pick the discriminating channel / strategy / threshold
        before presence detection is enabled to gate the lifecycle.
        """
        logger.info("Check chip pressed")
        self._stats.record(stats.CHIP_CHECK)
        if self.controller is None:
            ErrorWindow("No backend connection: connect first to read chip presence.")
            return
        MessageWindow(self._format_chip_presence_report(self.controller.chip_presence_report()))

    def check_heater(self):
        """Show the read-only broken/shorted heater diagnostic (P2-24).

        Classifies the proxy heater resistance from the live AI window. Drives no
        AO and never gates a run. Needs the heater powered (e.g. an iso hold) for
        a meaningful verdict -- at idle the verdict is ``unknown`` (no current).
        """
        logger.info("Check heater pressed")
        self._stats.record(stats.HEATER_CHECK)
        if self.controller is None:
            ErrorWindow("No backend connection: connect first to check the heater.")
            return
        MessageWindow(self._format_heater_health_report(self.controller.heater_health_report()))

    def _format_heater_health_report(self, report: dict) -> str:
        """Render a heater-health report dict into operator-readable text."""
        if not report.get("available"):
            return ("Heater health: no live signal yet.\n"
                    "Connect and let the stream run, then try again.")
        verdict = report.get("verdict", "unknown")
        lines = [
            "Heater health (read-only -- proxy resistance, no gating)",
            f"  verdict: {verdict.upper()}",
            f"  proxy R: {report.get('r_proxy'):.4g} (V/V; thresholds "
            f"broken>{report.get('broken_threshold'):.4g}, "
            f"shorted<{report.get('shorted_threshold'):.4g})",
            f"  powered samples in window: {report.get('n_valid')}",
        ]
        if report.get("reason"):
            lines.append(f"  note: {report['reason']}")
        return "\n".join(lines)

    def _format_chip_presence_report(self, report: dict) -> str:
        """Render a chip-presence report dict into operator-readable text."""
        if not report.get("available"):
            return ("Chip presence: no live signal yet.\n"
                    "Connect and let the stream run, then try again.")
        labels = getattr(self, "_ui_settings", None)
        labels = labels.channel_labels if labels is not None else {}
        lines = [
            "Chip presence (read-only -- no voltage applied)",
            f"Configured: strategy={report.get('configured_strategy')}, "
            f"channel={report.get('channel')}",
            "",
            "Candidate verdicts:",
        ]
        for name, v in report.get("verdicts", {}).items():
            lines.append(f"  {name:10s}: {'PRESENT' if v['present'] else 'absent '}  ({v['reason']})")
        lines.append("")
        lines.append("Per-channel window stats (V):")
        for ch in sorted(report.get("metrics", {})):
            m = report["metrics"][ch]
            name = labels.get(ch, f"ch{ch}")
            lines.append(
                f"  ch{ch} {name:5s}: mean={m['mean']:+.4g} std={m['std']:.4g} "
                f"min={m['min']:+.4g} max={m['max']:+.4g} p2p={m['p2p']:.4g}"
            )
        return "\n".join(lines)

    def rhcorr_autozero(self):
        """In-situ heater R-correction auto-zero (P1-33).

        Previews the trim to ``thtrcorr`` at the current operating point, then
        -- only on explicit confirmation -- writes the updated calibration to
        the user calibration file. Needs the heater powered (e.g. during an iso
        hold) so ``Rhtr`` is defined.
        """
        logger.info("R-corr auto-zero pressed")
        self._stats.record(stats.RHCORR)
        if self.controller is None:
            ErrorWindow("No backend connection: connect first to auto-zero R-correction.")
            return
        # It rewrites the calibration: not under a recorded run (whose result
        # is calibrated with it); allowed during an eternal hold.
        if self._refuse_while_busy("R-correction auto-zero", allow_hold=True):
            return
        rep = self.controller.rhcorr_report()
        if not rep.get("available"):
            MessageWindow(
                "R-correction auto-zero unavailable:\n"
                f"{rep.get('reason', 'no data')}"
            )
            return
        if rep.get("diverged"):
            MessageWindow(
                "R-correction iteration diverged at this operating point; "
                "thtrcorr would reset to 0. Check the heater drive and retry."
            )
            return
        preview = (
            "Heater R-correction auto-zero (P1-33)\n"
            f"  operating point: R = {rep['r_op']:.4g} (V/V), "
            f"T_target = Ttpl+Taux = {rep['t_target']:.3f} C\n"
            f"  samples used: {rep['n_valid']}\n"
            f"  residual: {rep['residual_c']:.4g} C "
            f"({'converged' if rep['converged'] else 'NOT converged'})\n\n"
            f"  thtrcorr: {rep['corr_old']:.6g}  ->  {rep['corr']:.6g}\n\n"
            f"Overwrite the active calibration file?\n  {rep.get('target_path', '(active calibration)')}"
        )
        if YesCancelWindow(preview).exec() != qt.QMessageBox.Yes:
            logger.info("R-corr auto-zero cancelled by operator")
            return
        result = self.controller.apply_rhcorr()
        if not result.get("available"):
            MessageWindow(
                "R-correction auto-zero failed:\n"
                f"{result.get('reason', 'no data')}"
            )
            return
        written = result.get("written_to", "")
        if written:
            self.calibPathInput.setText(_relative_if_under_cwd(written))
            self.calibPathInput.setCursorPosition(0)
            self.settings.calib_path = _relative_if_under_cwd(written)
        MessageWindow(
            "R-correction auto-zero applied:\n"
            f"  thtrcorr: {result['corr_old']:.6g}  ->  {result['corr']:.6g}\n"
            f"  residual: {result['residual_c']:.4g} C\n"
            f"  written to: {written}"
        )

    def run_no_hardware(self):
        # Fallback when the Tango path is unavailable: switch to the
        # in-process LocalDeviceController (mock when no DAQ is attached),
        # so experiments and live streaming still work.
        self.sysNoHardware.setChecked(True)
        self.controlTabsWidget.setCurrentIndex(0)
        self.mainTabWidget.setCurrentIndex(0)
        if self.controller is None:
            self._connect_local()
    # ===================================
    # Calibration   

    def select_calibration_file(self):
        if self._refuse_while_busy("Changing the calibration file"):
            return
        fname = qt.QFileDialog.getOpenFileName(self, "Choose calibration file", None, "*.json")[0]
        if fname:
            self.settings.calib_path = _relative_if_under_cwd(fname)
            self.calibPathInput.setText(self.settings.calib_path)
            logger.info("Calibration file selected: %s", self.settings.calib_path)
        self.calibPathInput.setCursorPosition(0)

    def apply_calib(self):
        if self.controller is None:
            return
        if self._refuse_while_busy("Applying a calibration"):
            return
        fpath = self.calibPathInput.text()
        logger.info("Apply calibration: %s", fpath)
        if os.path.exists(os.path.abspath(fpath)):
            # The armed AO profile was converted T -> V with the old calibration.
            self._disarm("calibration changed")
            with open(self.calibPathInput.text(), 'r') as f:
                raw_calib = json.load(f)
                str_calib = json.dumps(raw_calib)
                self.controller.load_calibration(str_calib)
                self.controller.apply_calibration()
                self.get_calib_from_device()

    def apply_default_calib(self):
        if self.controller is None:
            return
        if self._refuse_while_busy("Applying the default calibration"):
            return
        logger.info("Apply default calibration")
        self._disarm("calibration changed")
        self.controller.apply_default_calibration()
        self.get_calib_from_device()
        self.calibPathInput.setText(os.path.abspath(DEFAULT_CALIBRATION_FILE_REL_PATH))
        self.calibPathInput.setCursorPosition(0)

    def get_calib_from_device(self):
        if self.controller is None:
            return
        calib_dict = self.controller.get_calibration()
        self.calibration = Dict2Class(calib_dict)

    def view_calibraton_info(self):
        logger.debug("Calibration info dialog opened")
        self.calibWindow = calibWindow(parent=self)
        self.calibWindow.show()
    
    # ===================================
    # Settings
    def preload_settings(self):
        if not os.path.exists(SETTINGS_FOLDER_REL_PATH):
            os.makedirs(SETTINGS_FOLDER_REL_PATH)
        if not os.path.exists(SETTINGS_FILE_REL_PATH):
            shutil.copy(DEFAULT_SETTINGS_FILE_REL_PATH, SETTINGS_FILE_REL_PATH)
        if not os.path.exists(DATA_FOLDER_REL_PATH):
            os.makedirs(DATA_FOLDER_REL_PATH)

        self.load_settings_from_file()
        if not getattr(self, "settings", None):
            raise SystemExit("Failed to load settings; cannot start UI.")

        if not os.path.exists(self.settings.data_path):
            error_text = "Incorrect data path specified.\nIt will be set to {}".format(DATA_FOLDER_REL_PATH)
            ErrorWindow(error_text)
            self.settings.data_path = _relative_if_under_cwd(DATA_FOLDER_REL_PATH)
        self.sysDataPathInput.setText(self.settings.data_path)
        self.sysDataPathInput.setCursorPosition(0)

        if not os.path.exists(self.settings.calib_path):
            error_text = "Incorrect calibration file specified.\nIt will be set to default calibration."
            ErrorWindow(error_text)
            self.settings.calib_path = _relative_if_under_cwd(DEFAULT_CALIBRATION_FILE_REL_PATH)
        self.calibPathInput.setText(self.settings.calib_path)
        self.calibPathInput.setCursorPosition(0)

        self.scanSampleRateInput.setText(str(self.settings.sample_rate))

        self.freqInput.setText(str(self.settings.modulation_frequency))
        self.amplitudeInput.setText(str(self.settings.modulation_amplitude))
        self.offsetInput.setText(str(self.settings.modulation_offset))  

    def apply_sample_rate(self):
        if self.controller is None:
            return
        if self._refuse_while_busy("Changing the sample rate"):
            return
        try:
            rate = int(self.scanSampleRateInput.text())
        except ValueError:
            ErrorWindow("Sample rate must be an integer (Hz).")
            return
        # Session override of the selected mode's rate; AO == AI is kept by the
        # controller, which rejects odd / sub-Nyquist rates. Only confirm the
        # Apply gate (enabling arm/set) once the rate is accepted.
        mode = self._selected_mode()
        try:
            self.controller.override_mode_rate(mode, rate)
        except ValueError as exc:
            ErrorWindow(f"Invalid sample rate:\n{exc}")
            return
        logger.info("Apply sample rate: %d Hz (mode=%s)", rate, mode)
        # An armed profile was built at the previous rate; replaying it at the
        # new one would time-scale the program (ramp rates included).
        self._disarm("sample rate changed")
        # Persist the per-mode rate so the back-end (which reads settings.json
        # at connect) and the next session use what was applied.
        self.settings.set_mode_sample_rate(mode, rate)
        self._persist_settings("sample rate")
        self._set_rate_confirmed(True)

    def reset_sample_rate(self):
        """Discard an unapplied rate edit: back to the saved rate of this mode
        (also on the back-end), so screen, back-end and file agree."""
        if self.controller is None:
            return
        if self._refuse_while_busy("Resetting the sample rate"):
            return
        mode = self._selected_mode()
        rate = int(self.settings.sample_rate_by_mode.get(mode, self.settings.sample_rate))
        try:
            self.controller.override_mode_rate(mode, rate)
        except ValueError as exc:
            ErrorWindow(f"The saved {mode} sample rate is invalid:\n{exc}")
            return
        self._disarm("sample rate reset")
        self.scanSampleRateInput.setText(str(rate))
        logger.info("Reset sample rate: %d Hz (mode=%s)", rate, mode)
        self._set_rate_confirmed(True)

    def _persist_settings(self, what: str) -> None:
        """Save settings.json now so an applied change survives a restart."""
        try:
            self.save_settings_to_file()
            self._stats.record(stats.SETTINGS_SAVED)
        except Exception as exc:
            logger.exception("Could not save settings after a %s change", what)
            ErrorWindow(f"The {what} change is applied for this session but could "
                        f"not be saved to the settings file:\n{exc}")

    def get_sample_rate_from_device(self):
        if self.controller is None:
            return self.settings.sample_rate
        return self.controller.get_sample_rate()

    def apply_modulation_params(self):
        """Apply the modulation to the running back-end and persist it.

        All-or-nothing: the back-end validates first (finite, >= 0, Nyquist for
        every mode rate, peak within safe_voltage); only then the GUI settings
        change and are saved. Any armed program is discarded -- slow bakes the
        modulation into its AO profile at arm.
        """
        if self._refuse_while_busy("Changing the modulation"):
            return
        try:
            freq = float(self.freqInput.text())
            amp = float(self.amplitudeInput.text())
            off = float(self.offsetInput.text())
        except ValueError:
            ErrorWindow("Modulation inputs must be numeric.")
            return
        if self.controller is not None:
            try:
                self.controller.set_modulation(freq, amp, off)
            except NotImplementedError as exc:
                ErrorWindow(f"Modulation not applied: {exc}.")
                return
            except ValueError as exc:
                ErrorWindow(f"Invalid modulation -- not applied:\n{exc}")
                return
        self.settings.modulation_frequency = freq
        self.settings.modulation_amplitude = amp
        self.settings.modulation_offset = off
        self._disarm("modulation changed")
        self._persist_settings("modulation")
        logger.info("Apply modulation: f=%s Hz, amp=%s V, offset=%s V", freq, amp, off)

    def reset_modulation_params(self):
        self.freqInput.setText(str(self.settings.modulation_frequency))
        self.amplitudeInput.setText(str(self.settings.modulation_amplitude))
        self.offsetInput.setText(str(self.settings.modulation_offset))
        logger.info("Reset modulation params")


    # ===================================
    # Mode selection (fast / slow / iso)
    # ===================================
    #: Ramp-editor widgets shared by fast and slow modes.
    _RAMP_WIDGET_NAMES = (
        "experimentTimeComboBox", "experimentTempComboBox", "experimentTable",
        "loadTxtButton", "armButton", "stopButton", "startButton",
        "holdFinalValue",
        # Segment editor (P1-39); hidden for iso like the rest of the ramp UI.
        "inputModeLabel", "segInputRadio", "rawInputRadio",
        "segStartTempLabel", "segStartTempInput", "segmentTable", "segHintLabel",
    )
    #: Set/Off widgets used by iso mode only.
    _ISO_WIDGET_NAMES = (
        "isoLabel", "setComboBox", "setInput", "setInputUnits",
        "unsetTempVoltButton", "setTempVoltButton",
    )

    def _selected_mode(self) -> str:
        """Backend mode name for the current combo selection."""
        return self.modeComboBox.currentText().strip().lower()

    def _on_mode_changed(self):
        """Show the ramp editor for fast/slow, the Set/Off block for iso.

        Fast and slow are identical from the GUI's side -- both drive the
        ramp table; the only difference is the mode name sent on arm/run
        (slow adds AC modulation in the backend). Iso is a static
        set-and-hold, so it uses its own controls.
        """
        logger.info("Mode changed -> %s", self._selected_mode())
        # The armed program belongs to the previous mode: Start must not run it.
        self._disarm("mode changed")
        is_iso = self._selected_mode() == "iso"
        for name in self._RAMP_WIDGET_NAMES:
            getattr(self, name).setVisible(not is_iso)
        for name in self._ISO_WIDGET_NAMES:
            getattr(self, name).setVisible(is_iso)
        # For fast/slow, only one of the two program editors is shown at a time.
        if not is_iso:
            self._on_program_input_mode_changed()
        # Switching modes changes the configured sample rate (P1-31). Show the
        # new mode's rate and require an explicit Apply before arming/setting.
        if self.controller is not None:
            self.scanSampleRateInput.setText(str(self.controller.rate_for_mode(self._selected_mode())))
            self._set_rate_confirmed(False)

    def _set_rate_confirmed(self, confirmed: bool) -> None:
        """Gate the experiment-launch buttons on the Apply state (P1-31)."""
        self._rate_confirmed = confirmed
        self._update_controls()

    def _disarm(self, reason: str) -> None:
        """Discard the armed ramp program (Start disabled until the next Arm)."""
        if self._armed_mode is not None:
            logger.info("Armed %s program discarded (%s); press Arm again",
                        self._armed_mode, reason)
        self._armed_mode = None
        self._update_controls()

    def _on_program_edited(self, *_args) -> None:
        """Slot for every program-editor change signal: discard the armed
        program so Start can only run what the editor shows."""
        self._disarm("program edited")

    def _armed_for_selected_mode(self) -> bool:
        """True if the armed program belongs to the currently selected mode."""
        return self._armed_mode is not None and self._armed_mode == self._selected_mode()

    def _refuse_while_busy(self, action: str, allow_hold: bool = False) -> bool:
        """Refuse ``action`` while a run (or, unless ``allow_hold``, an eternal
        hold) is active. Returns True -- after an error pop-up -- if refused.

        Backs up the disabled buttons for paths that bypass them (the
        non-modal calibration / settings dialogs, programmatic calls).
        """
        if self._run_thread is not None:
            reason = "an experiment is running"
        elif not allow_hold and self._controller_holding():
            reason = "an iso hold is active"
        else:
            return False
        logger.warning("%s refused: %s", action, reason)
        ErrorWindow(f"{action} is not possible while {reason}.\n"
                    "Stop it first (Stop / Off / HEATER OFF).")
        return True

    def _controller_holding(self) -> bool:
        """True while an eternal iso hold drives the heater."""
        return self.controller is not None and bool(
            getattr(self.controller, "is_holding", False))

    def _update_controls(self) -> None:
        """Derive every launch/stop button's enable state from the session.

        Single source of truth (call it after any state change):

        * a run in flight -> only Stop, iso Off and HEATER OFF act;
        * an eternal iso hold -> the hold must be ended (Off / HEATER OFF)
          before another mode can be selected, armed or started: its
          CONTINUOUS AO scan would collide with the next run's AO, and the iso
          Off button is hidden in the other modes. Set stays enabled (re-Set
          changes the setpoint);
        * Start only while the armed program belongs to the selected mode.
        """
        connected = self.controller is not None
        running = self._run_thread is not None
        locked = running or self._controller_holding()
        # Connect only from the disconnected state (a second connect would
        # orphan the live controller); the backend choice is fixed meanwhile.
        self.sysOnButton.setEnabled(not connected)
        self.sysNoHardware.setEnabled(not connected)
        # Data path / calibration / sample rate / modulation are frozen while
        # the heater is under program control: a rate change restarts the live
        # ring under the recorder, a calibration change alters T -> V mid-run.
        self.experimentBox.setEnabled(connected and not locked)
        self.controlTab.setEnabled(connected)
        self.heaterOffButton.setEnabled(connected)
        # R-corr writes the calibration: not during a recorded run (allowed
        # during an eternal hold -- it needs a powered heater).
        self.rhcorrButton.setEnabled(not running)
        self.modeComboBox.setEnabled(not locked)
        self.armButton.setEnabled(not locked and self._rate_confirmed)
        self.startButton.setEnabled(not locked and self._armed_for_selected_mode())
        self.stopButton.setEnabled(running)
        self.setTempVoltButton.setEnabled(not running and self._rate_confirmed)
        self._refresh_heater_indicator()

    def _segment_mode(self) -> bool:
        """True when the segment editor (not the raw points table) is active."""
        return self.segInputRadio.isChecked()

    def _on_program_input_mode_changed(self, _checked: bool = False) -> None:
        """Show the segment editor or the raw points table (P1-39).

        Only meaningful for fast/slow; iso hides both via ``_on_mode_changed``.
        """
        seg = self._segment_mode()
        logger.debug("Program input mode -> %s", "segments" if seg else "raw points")
        for name in ("segStartTempLabel", "segStartTempInput", "segmentTable", "segHintLabel"):
            getattr(self, name).setVisible(seg)
        for name in ("experimentTimeComboBox", "experimentTempComboBox", "experimentTable"):
            getattr(self, name).setVisible(not seg)
        # The other editor is now the source of the program.
        self._disarm("program input mode changed")

    # ===================================
    # Fast / slow heating (ramp editor)

    def fh_arm(self):
        """Build the ramp program (segment editor or raw points) and arm it."""
        # Arming replaces the back-end's mode object -- never under a running
        # experiment or an eternal hold.
        if self._refuse_while_busy("Arming a program"):
            return
        # Whatever was armed before is superseded -- even if this arm fails,
        # Start must not fall back to the previous program.
        self._disarm("re-arm")
        if self._segment_mode():
            built = self._build_tables_from_segments()
            if built is None:
                return  # invalid input -- a warning was already shown
            time_table, temp_table = built
            heater_value_key = "temp"
            x_label, y_label = "Time (ms)", "Temp (°C)"
        else:
            built = self._build_tables_from_raw()
            if built is None:
                return
            time_table, temp_table, heater_value_key, x_label, y_label = built
        self.time_table = time_table
        self.temp_table = temp_table
        self._arm_with_tables(heater_value_key, x_label, y_label)

    def _build_tables_from_raw(self):
        """Raw points table -> ``(time_ms, value, heater_key, x_label, y_label)``.

        Returns ``None`` (after showing a warning) on empty / non-numeric input.
        """
        xOption = 1000 if self.experimentTimeComboBox.currentIndex() == 1 else 1  # s -> ms
        # 0 - temp (deg C), 1 - volt (V). Heater channel key depends on this.
        is_voltage_program = self.experimentTempComboBox.currentIndex() == 1
        heater_value_key = "volt" if is_voltage_program else "temp"
        uncorrectedProfile = np.array([[], []], dtype=float)
        for i in range(self.experimentTable.rowCount()):
            # Cells are populated with QTableWidgetItem('0') in mainWindowUi
            # __init__, so item(i, c) is never None here.
            t_item = self.experimentTable.item(i, 0)
            v_item = self.experimentTable.item(i, 1)
            assert t_item is not None and v_item is not None
            # Block the launch with a warning rather than crash on a cell the
            # user left blank or filled with non-numeric text.
            try:
                t_val = float(t_item.text())
                v_val = float(v_item.text())
            except ValueError:
                ErrorWindow(
                    f"Invalid value in program table row {i + 1}: "
                    "time and value must be numbers."
                )
                return None
            uncorrectedProfile = np.hstack((uncorrectedProfile, [[t_val], [v_val]]))
        # Trim trailing zero-padded rows: keep up to the row with max time.
        # If every cell is zero the resulting profile would have duration 0,
        # which the backend (rightly) rejects -- fail loudly here instead of
        # sending a degenerate program over Tango.
        if not np.any(uncorrectedProfile[0] > 0):
            ErrorWindow("Program table is empty: enter at least one row with time > 0.")
            return None
        correctedProfile = uncorrectedProfile[:, :(np.argmax(uncorrectedProfile[0]) + 1)]
        correctedProfile = np.insert(correctedProfile, 0, 0, axis=1)
        time_table = xOption * correctedProfile[0]   # s -> ms if needed
        temp_table = correctedProfile[1]
        return (time_table, temp_table, heater_value_key,
                self.experimentTimeComboBox.currentText(),
                self.experimentTempComboBox.currentText())

    def _build_tables_from_segments(self):
        """Compile the segment editor into ``(time_ms, temp)`` arrays (P1-39).

        heat/cool rows are entered as Rate (K/s) + Target (deg C); the duration
        is derived (``|target - cur| / rate``). iso rows use Dur (s). The result
        feeds the same ``segments_to_program`` core the backend tests use, then
        the usual arm-time limit validation (P1-38). Returns ``None`` (after a
        warning) on any invalid input. Blank-Type rows are skipped.
        """
        try:
            start_temp = float(self.segStartTempInput.text())
        except ValueError:
            ErrorWindow("Start T must be a number (deg C).")
            return None
        segments = []
        cur = start_temp
        for row in range(self.segmentTable.rowCount()):
            typ = self.segmentTable.cellWidget(row, 0).currentText().strip()
            if not typ:
                continue
            target_txt = self.segmentTable.item(row, 2).text().strip()
            if typ == "iso":
                dur_txt = self.segmentTable.item(row, 3).text().strip()
                try:
                    dur_s = float(dur_txt)
                except ValueError:
                    ErrorWindow(f"Segment row {row + 1} (iso): Dur (s) must be a number.")
                    return None
                segments.append({"type": "iso", "duration_ms": dur_s * 1000.0})
                continue
            # heat / cool: rate + target; duration is derived.
            rate_txt = self.segmentTable.item(row, 1).text().strip()
            try:
                rate = float(rate_txt)
                target = float(target_txt)
            except ValueError:
                ErrorWindow(
                    f"Segment row {row + 1} ({typ}): Rate (K/s) and Target (deg C) "
                    "must be numbers."
                )
                return None
            if rate <= 0:
                ErrorWindow(f"Segment row {row + 1} ({typ}): Rate must be > 0 K/s.")
                return None
            if target == cur:
                ErrorWindow(
                    f"Segment row {row + 1} ({typ}): Target equals the current T "
                    f"({cur:g} C); use an iso row to hold."
                )
                return None
            segments.append({
                "type": typ,
                "target": target,
                "duration_ms": abs(target - cur) / rate * 1000.0,
            })
            cur = target
        if not segments:
            ErrorWindow("No segments defined: add at least one heat / iso / cool row.")
            return None
        try:
            prog = segments_to_program(segments, start_temp=start_temp)
        except ValueError as exc:
            ErrorWindow(f"Invalid segment program: {exc}")
            return None
        return np.asarray(prog["time"], dtype=float), np.asarray(prog["temp"], dtype=float)

    def _arm_with_tables(self, heater_value_key, x_label, y_label):
        """Plot ``self.time_table`` / ``self.temp_table`` and arm the backend.

        Shared tail of the raw-points and segment paths: builds the ch0/ch1/ch2
        AO program, plots the curve, and arms -- blocking the launch with a
        warning if the safety limits reject the program (P1-38).
        """
        self.progressBar.setValue(0)
        self.controlTabsWidget.setCurrentIndex(1)
        self.progPlot.resultPlot.clear()

        self.progPlot.resultPlot.addCurve(x=self.time_table, y=self.temp_table,
                                          legend="temperature",
                                          color=self.progPlot.curveColors['red'])
        self.progPlot.resultPlot.getXAxis().setLabel(x_label)
        self.progPlot.resultPlot.getYAxis().setLabel(y_label)

        # generating time_temp_volt_tables as dict, converting it to str to pass
        # to controller.arm
        self.time_temp_volt_tables = {'ch0': {}, 'ch1': {}, 'ch2': {}}

        # 0.1V on channel 0
        self.time_temp_volt_tables['ch0']['time'] = self.time_table.tolist()
        self.time_temp_volt_tables['ch0']['volt'] = [0.1] * len(self.time_table)

        # Signal to heater - channel 1 (use the unit selected by the user;
        # silently sending ``temp`` while the user picked ``Voltage`` would
        # send the value through the calibration polynomial, which is wrong).
        self.time_temp_volt_tables['ch1']['time'] = self.time_table.tolist()
        self.time_temp_volt_tables['ch1'][heater_value_key] = self.temp_table.tolist()

        # 2.5V trigger signal like gate form
        self.time_temp_volt_tables['ch2']['time'] = self.time_table.tolist()
        self.time_temp_volt_tables['ch2']['time'].insert(-1, self.time_temp_volt_tables['ch2']['time'][-1] - 1)
        self.time_temp_volt_tables['ch2']['volt'] = [2.5] * (len(self.time_table) + 1)
        self.time_temp_volt_tables['ch2']['volt'][-1] = 0

        self.time_temp_volt_tables_str = json.dumps(self.time_temp_volt_tables)
        if self.controller is None:
            return  # no backend: program plotted, but cannot be armed
        if not self._rate_confirmed:
            ErrorWindow("Press Apply to confirm the sample rate before arming.")
            return
        # Fast and slow share this ramp program; the backend mode name picks
        # whether AC modulation is layered on (slow) or not (fast). Arming runs
        # the operator safety limits (per-mode temp range + ramp-rate bounds);
        # block the launch with a warning if the program violates them instead
        # of letting the ValueError escape unhandled (P1-38).
        try:
            self.controller.arm(self._selected_mode(), self.time_temp_volt_tables_str)
        except SafeVoltageError as exc:
            # Heater would exceed safe_voltage -- block Start + pop up, count it.
            logger.warning("Arm blocked -- safe voltage (mode=%s): %s", self._selected_mode(), exc)
            self._stats.record(stats.SAFE_VOLTAGE_BLOCKED)
            ErrorWindow(f"Unsafe program -- not armed:\n{exc}")
            return
        except ValueError as exc:
            logger.warning("Arm rejected (mode=%s): %s", self._selected_mode(), exc)
            self._stats.record(stats.ARM_REJECTED)
            ErrorWindow(f"Cannot arm experiment: {exc}")
            return
        logger.info("Armed %s: %d program points (input=%s)",
                    self._selected_mode(), len(self.time_table),
                    "segments" if self._segment_mode() else "raw")
        self._armed_mode = self._selected_mode()
        self._update_controls()  # Start now runs exactly this program
        self._stats.record(stats.ARM)

    def _fh_plot_df(self, df):
        """Plot the result DataFrame returned by ``controller.run_*``."""
        self.resultsDataWidget.clear()
        if df is not None and not df.empty:
            _keys = list(df.keys())
            if 'time' in _keys:
                _keys.remove('time')
            for idx, key in enumerate(_keys):
                color = self.resultsDataWidget.curveColors[list(self.resultsDataWidget.curveColors.keys())[idx % len(self.resultsDataWidget.curveColors)]]
                self.resultsDataWidget.addCurve(df['time'],
                                                df[key],
                                                legend=key,
                                                color=color)
            for curve in self.resultsDataWidget.resultPlot.getItems():
                if curve.getName() != "temp":
                    curve.setVisible(False)
            self.mainTabWidget.setCurrentIndex(1)
        self.resultsDataWidget.resultPlot.resetZoom()

    def fh_run(self):
        logger.info("Start pressed (mode=%s)", self._selected_mode())
        if self.controller is None:
            ErrorWindow("No backend connection: cannot run experiment.")
            return
        if not self._armed_for_selected_mode():
            # controller.run() runs whatever the backend armed last -- possibly
            # another mode or a stale program -- so never call it unarmed.
            logger.warning("Start refused: no %s program armed", self._selected_mode())
            ErrorWindow(
                f"No {self._selected_mode()} program is armed.\n"
                "Press Arm first (any change of mode, program, sample rate or "
                "calibration discards the armed program)."
            )
            return
        cal_path = self._next_data_path(self._selected_mode())
        if cal_path is None:
            return  # data folder unusable -- an error was shown, nothing ran
        # "hold final value" unticked (default): the run ends at 0 V.
        self._start_run_worker(cal_path=cal_path,
                               hold_final_value=self.holdFinalValue.isChecked())

    def _next_data_path(self, mode: str) -> Optional[str]:
        """Unique per-run result file in the chosen data folder.

        ``<DataPath>/<Data.FileNameTemplate>`` (front-end config) with the run's
        timestamp and mode. A run never overwrites an earlier result: if the
        file -- or the ``<name>_raw.h5`` sibling a streaming run also writes --
        already exists, ``_1``, ``_2``, ... is appended. Returns None (after an
        error pop-up) if the folder cannot be created or is not writable.
        """
        folder = self.settings.data_path
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            ErrorWindow(f"Cannot use the data folder {folder!r}:\n{exc}\n"
                        "Choose another data path.")
            return None
        if not os.access(folder, os.W_OK):
            ErrorWindow(f"The data folder {folder!r} is not writable.\n"
                        "Choose another data path.")
            return None
        stamp = datetime.now().strftime(self._ui_settings.data_timestamp_format)
        name = self._ui_settings.data_file_template.format(timestamp=stamp, mode=mode)
        base, ext = os.path.splitext(os.path.join(folder, name))
        candidate, n = base + ext, 1
        while (os.path.exists(candidate)
               or os.path.exists(f"{os.path.splitext(candidate)[0]}_raw{ext}")):
            candidate = f"{base}_{n}{ext}"
            n += 1
        return candidate

    def _start_run_worker(self, cal_path: Optional[str] = None,
                          hold_final_value: bool = False) -> bool:
        """Launch ``controller.run()`` on a worker thread (P1-17 step 7).

        ``run()`` can block for the whole experiment (slow / finite-iso last
        minutes to hours), so doing it inline would freeze the GUI and make Stop
        impossible. The worker writes the full record to ``cal_path`` (see
        ``_next_data_path``) and emits the outcome; we plot it (decimated) on
        completion. ``hold_final_value`` keeps a completed program's final value
        on the DAC instead of ending at 0 V. Returns False if a run is already
        in flight or there is no backend.
        """
        if self.controller is None or self._run_thread is not None:
            return False
        worker = _RunWorker(self.controller, cal_path=cal_path,
                            hold_final_value=hold_final_value)
        worker.finished.connect(self._on_run_finished)
        self._run_worker = worker  # keep a reference so it is not GC'd
        self._final_value_held = False  # the new run takes over the AO
        self._run_thread = threading.Thread(target=worker.run, daemon=True)
        self._run_thread.start()
        self._update_controls()
        self._stats.record(stats.RUN_STARTED)
        return True

    def _on_run_finished(self, outcome):
        """Main-thread slot: update the heater state, then plot the finished
        run (decimated from disk). ``outcome`` is the ``_RunWorker`` dict."""
        if outcome.get("worker") is not self._run_worker:
            # A run that disconnect() gave up waiting for: its backend was torn
            # down (and AO zeroed) meanwhile, so its outcome must not touch the
            # state of the current session.
            logger.warning("Ignoring the outcome of a stale run (backend was disconnected)")
            return
        self._run_thread = None
        self._run_worker = None
        result = outcome.get("result")
        error = outcome.get("error")
        # After the run the heater is driven only if its final value is held.
        self._final_value_held = bool(outcome.get("held_final"))
        self._heater_driven = self._final_value_held
        zero_failed = (not self._final_value_held
                       and outcome.get("heater_zeroed") is False
                       and self.controller is not None)
        self._zero_unconfirmed = zero_failed  # indicator: UNCONFIRMED, not OFF
        self._update_controls()
        self._stats.record(stats.RUN_FINISHED)
        if zero_failed:
            heater_note = ("WARNING: 0 V could not be confirmed on every AO channel "
                           "(see the log) -- press HEATER OFF or OFF and check the rig.")
        elif self._final_value_held:
            heater_note = "The final program value is held on the heater (FINAL VALUE)."
        else:
            heater_note = "The heater was driven to 0 V."

        if error:
            # The back-end fails loud (overrun, scan not running, ...): surface it.
            logger.error("Run failed: %s", error)
            self._show_run_status("Last run FAILED (see the log)")
            ErrorWindow(f"The run failed:\n{error}\n\n{heater_note}")
            self._fh_plot_df(pd.DataFrame())
            return
        if zero_failed:
            ErrorWindow(
                "The run ended but 0 V could not be confirmed on every AO "
                "channel (see the log).\nPress HEATER OFF or OFF (disconnect), "
                "and check the rig."
            )
        if result is None:
            logger.error("Run finished without a result (nothing armed in the back-end?)")
            self._show_run_status("Last run did not start")
            ErrorWindow("The run did not start: nothing was armed in the back-end.\n"
                        "Press Arm and try again.")
            self._fh_plot_df(pd.DataFrame())
            return
        if result.rows == 0:
            # No data (e.g. aborted before the first sample); clear the result
            # plot rather than read a file that was never written.
            logger.info("Run finished: no data (aborted=%s)", result.aborted)
            self._show_run_status(f"Last run ({result.mode}): no data", result.cal_path)
            if result.aborted:
                MessageWindow("The run was aborted before any data was recorded.")
            self._fh_plot_df(pd.DataFrame())
            return
        logger.info("Run finished: %d rows -> %s (aborted=%s)",
                    result.rows, result.cal_path, result.aborted)
        name = os.path.basename(result.cal_path)
        if result.aborted:
            self._show_run_status(
                f"Last run ({result.mode}): ABORTED, {result.rows} rows -> {name}",
                result.cal_path)
            MessageWindow(f"The run was aborted (Stop): partial data "
                          f"({result.rows} rows) saved to\n{result.cal_path}")
        else:
            self._show_run_status(
                f"Last run ({result.mode}): {result.rows} rows -> {name}", result.cal_path)
        try:
            data = read_calibrated_h5(
                result.cal_path, max_points=self._ui_settings.result_max_plot_points)
        except Exception as exc:
            logger.exception("Could not read the result file %s", result.cal_path)
            ErrorWindow(f"The run finished, but its result file could not be read "
                        f"for plotting:\n{exc}\n\nFile: {result.cal_path}")
            return
        self._fh_plot_df(pd.DataFrame(data))

    def _show_run_status(self, text: str, path: str = "") -> None:
        """Last-run summary in the status bar; the full file path in the tooltip."""
        self.status_label.setText(text)
        self.status_label.setToolTip(path)

    def fh_stop(self):
        """Abort an in-flight run (zeroes the heater + finalises a partial)."""
        logger.info("Stop pressed")
        self._stats.record(stats.STOP)
        if self.controller is not None:
            self.controller.stop_run()
        self._update_controls()

    def heater_off_pressed(self):
        """Always-visible HEATER OFF (any mode): abort a running experiment, or
        end any hold / held final value at 0 V."""
        logger.info("HEATER OFF pressed")
        self._stats.record(stats.HEATER_OFF)
        if self.controller is None:
            ErrorWindow("No backend connection: nothing to switch off.")
            return
        self._heater_off_now()

    # ===================================
    # Iso (set) mode
    # The "Set" / "Off" pair must target the *same* AO channel so that "Off"
    # actually neutralises the previous "Set". The heater is wired on ch1 in
    # ``fh_arm`` above (and is the default ``modulation_channel`` in the
    # backend), so both endpoints write to ch1.
    HEATER_CHANNEL_KEY = HEATER_AO

    def set_temp_volt(self):
        if self.controller is None:
            ErrorWindow("No backend connection: cannot set iso value.")
            return
        # Re-Set during an eternal hold changes the setpoint (allowed); during
        # a recorded run it would re-arm under the running experiment.
        if self._refuse_while_busy("Setting an iso value", allow_hold=True):
            return
        if not self._rate_confirmed:
            ErrorWindow("Press Apply to confirm the sample rate before setting iso.")
            return
        try:
            value = float(self.setInput.text())
        except ValueError:
            ErrorWindow("Iso input must be numeric.")
            return
        # Optional hold duration (seconds). Only an EMPTY field means an endless
        # hold until Off; anything else must be a finite number >= 1 ms -- "0"
        # or a negative value must not silently become an endless hold.
        duration: Optional[float] = None
        dtext = self.setDurationInput.text().strip()
        if dtext:
            try:
                duration = float(dtext)
            except ValueError:
                duration = float("nan")
            if not math.isfinite(duration) or round(duration * 1000) < 1:
                ErrorWindow(
                    "Iso duration must be a positive number of seconds (at least "
                    "0.001 s), or empty for an endless hold until Off."
                )
                return
        key = "temp" if self.setComboBox.currentText() == "Temperature" else "volt"
        logger.info("iso Set: %s=%s, duration=%s", key, value,
                    f"{duration}s" if duration is not None else "hold")
        # Arming iso replaces the backend's armed mode: any ramp program armed
        # from the editor is gone, so Start must not claim it is still armed.
        self._disarm("iso Set")
        if duration is not None:
            # Finite iso experiment: arm a constant program of duration D and run
            # it on the worker thread -- this RECORDS (raw U + calibrated T) and
            # auto-stops after D (P1-17 step 5/7). Off acts as the abort.
            program = {self.HEATER_CHANNEL_KEY: {
                "time": [0, int(round(duration * 1000))], key: [value, value]}}
            # Resolve the per-run result file first: nothing is armed if the
            # data folder is unusable.
            cal_path = self._next_data_path("iso")
            if cal_path is None:
                return
            # Block the launch with a warning if the iso setpoint is outside the
            # operator safety limits (per-mode temp range); see P1-38.
            try:
                self.controller.arm_iso_mode(json.dumps(program))
            except SafeVoltageError as exc:
                self._stats.record(stats.SAFE_VOLTAGE_BLOCKED)
                ErrorWindow(f"Unsafe iso setpoint -- not armed:\n{exc}")
                return
            except ValueError as exc:
                ErrorWindow(f"Cannot set iso value: {exc}")
                return
            self._heater_driven = True
            self._stats.record(stats.ISO_SET)
            if not self._start_run_worker(cal_path=cal_path):
                self._heater_driven = False  # a run was already in flight
        else:
            # Eternal hold (no recording): drive AO and hold until Off. The
            # persistent AI stream keeps the live plot alive (P1-5); the heater
            # is genuinely driven, so the live Thtr readout is meaningful.
            chan_temp_volt = {self.HEATER_CHANNEL_KEY: {key: value}}
            self.chan_temp_volt_str = json.dumps(chan_temp_volt)
            try:
                self.controller.arm_iso_mode(self.chan_temp_volt_str)
            except SafeVoltageError as exc:
                self._stats.record(stats.SAFE_VOLTAGE_BLOCKED)
                ErrorWindow(f"Unsafe iso setpoint -- not armed:\n{exc}")
                return
            except ValueError as exc:
                ErrorWindow(f"Cannot set iso value: {exc}")
                return
            self.controller.start_iso_hold()
            self._heater_driven = True
            self._final_value_held = False  # the hold now owns the AO
            self._update_controls()  # lock mode / Arm / Start while holding
            self._stats.record(stats.ISO_SET)

    def unset_temp_volt(self):
        """Iso "Off": abort a timed iso run, or end a hold at a true 0 V.

        Off never re-arms a "0 V" iso setpoint: with AC modulation configured
        that still added the modulation on top and left a clipped half-sine on
        the heater. It calls ``heater_off`` (``zero_ao``: stops the AO scan and
        drives every channel to 0 V), or ``stop_run`` while a run is in flight.
        """
        if self.controller is None:
            return
        logger.info("iso Off pressed")
        self._stats.record(stats.ISO_OFF)
        self._heater_off_now()

    def _heater_off_now(self) -> bool:
        """Abort a running experiment, or drive the heater to 0 V when idle.

        While a run is in flight, ``stop_run`` aborts it and the run's own abort
        path zeroes AO on the manager that owns the scan. Otherwise
        ``heater_off`` zeroes every AO channel and ends any eternal hold.
        Returns False (after an error pop-up) if 0 V could not be confirmed.
        """
        if self.controller is None:
            return False
        if self._run_thread is not None:
            self.controller.stop_run()
            return True
        self._cancel_iso_timer()
        ok = self.controller.heater_off()
        self._heater_driven = False
        self._final_value_held = False
        self._zero_unconfirmed = not ok  # indicator: UNCONFIRMED, never a false OFF
        self._update_controls()  # a hold ended -> unlock mode / Arm / Start
        if not ok:
            ErrorWindow(
                "Heater OFF could not be confirmed: 0 V was not confirmed on "
                "every AO channel (see the log).\nPress OFF to disconnect, and "
                "check the rig before continuing."
            )
        return ok

    def _cancel_iso_timer(self):
        if self._iso_timer is not None:
            self._iso_timer.stop()
            self._iso_timer = None



    # ===================================
    def save_settings_to_file(self, fpath=False):
        # function is used to save settings to default file or to special file if specified
        if not fpath:
            fpath = os.path.abspath(SETTINGS_FILE_REL_PATH)
        else:
            fpath = qt.QFileDialog.getSaveFileName(self, "Select file and path to save settings:", None, "*.json")[0]
        if fpath:
            with open(fpath, 'r') as f:
                file_settings = json.load(f)

            file_settings[SERVER_SETTINGS_FIELD] = self.settings.get_server_settings()
            file_settings[EXPERIMENT_SETTINGS_FIELD] = self.settings.get_exp_settings()

            with open(fpath, 'w') as f:
                json.dump(file_settings, f, separators=(',', ': '), indent=4)
            logger.info("Settings saved to %s", fpath)

    def load_settings_from_file(self, fpath=False):
        # function is used to load default settings or to load special config from file if specified
        if not fpath:
            fpath = os.path.abspath(SETTINGS_FILE_REL_PATH)
        else:
            # A successful load disconnects the device: never mid-experiment.
            if self._refuse_while_busy("Loading settings"):
                return
            fpath = qt.QFileDialog.getOpenFileName(self, "Choose file with settings:", None, "*.json")[0]
        try:
            self.settings = FrontSettings(fpath)
            logger.info("Settings loaded from %s", fpath)
            self.disconnect()
        except Exception:
            error_text = "Settings file is missing or corrupted! Settings will be reset to default."
            logger.warning("Settings load failed for %s; resetting to default", fpath)
            ErrorWindow(error_text)
            self.reset_settings()

    def reset_settings(self):
        # reset config params; used default attributes from Params class
        if self._refuse_while_busy("Resetting settings"):
            return
        logger.info("Settings reset to default")
        self.settings = FrontSettings(DEFAULT_SETTINGS_FILE_REL_PATH)

    def _heater_busy(self) -> bool:
        """True while the heater is under program control (run / hold / held
        final value)."""
        return self.controller is not None and (
            self._run_thread is not None
            or self._controller_holding()
            or self._final_value_held
        )

    def closeEvent(self, event):
        """Close: confirm while the heater is under program control, then stop
        everything before exiting -- abort any run / end any hold, drive AO to
        0 V and release the DAQ (``disconnect``) -- and save the settings.
        Cancel keeps the window and the experiment running."""
        if self._shut_down:
            # Already stopped + saved; re-entered through the close-all loop
            # below (closing one top-level window closes the others).
            return
        if self._heater_busy():
            state = self._heater_state_text()
            prompt = (
                f"The heater is under program control (state: {state}).\n\n"
                "Quit anyway? Any run or hold will be aborted and every AO "
                "channel driven to 0 V before the program exits."
            )
            if YesCancelWindow(prompt).exec() != qt.QMessageBox.Yes:
                logger.info("Close cancelled by operator (heater state %s)", state)
                if event is not None:
                    event.ignore()
                return
        self._shut_down = True
        logger.info(self._stats.summary())
        logger.info("PIONER GUI closing")
        try:
            # Abort run / end hold, AO -> 0 V, release the DAQ. Never rely on
            # the process-exit backstop, which races a still-running worker.
            self.disconnect()
        except Exception:
            logger.exception("Disconnect on close failed")
        self.save_settings_to_file()
        for window in qt.QApplication.topLevelWidgets():
            window.close()




