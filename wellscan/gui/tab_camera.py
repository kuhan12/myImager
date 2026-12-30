"""Tab 4: Basler camera configuration, live view and triggered acquisition."""
from __future__ import annotations

import datetime as dt
import logging
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget)

from ..core.runfile import save_image
from ..hw.acquisition import AcquisitionRun
from ..hw.basler_camera import BaslerCamera
from ..hw.autofocus_run import scan_focus_z
from ..hw.multipass import MultiPassRun, focus_in_use
from .widgets import ImageView, dspin, run_async

log = logging.getLogger("wellscan")

PIXEL_FORMATS = ["Mono8", "Mono10", "Mono12", "Mono10p", "Mono12p"]
TRIG_SOURCES = ["Line1", "Line3", "Line4", "Software"]
ACTIVATIONS = ["RisingEdge", "FallingEdge"]
OUT_LINES = ["Line2", "Line3", "Line4"]
OUT_SOURCES = ["Off", "ExposureActive", "FrameTriggerWait", "FrameBurstTriggerWait", "UserOutput1"]


class _Bridge(QObject):
    frame = Signal(object, str)
    acq_done = Signal(int, int)
    status = Signal(str)


class CameraTab(QWidget):
    changed = Signal()

    def __init__(self, main):
        super().__init__()
        self.main = main
        self.cam: BaslerCamera = main.camera
        self.run: AcquisitionRun | None = None
        self._loading = False
        self._last_img = None
        self._last_show = 0.0
        self.bridge = _Bridge()
        self.bridge.frame.connect(self._show)
        self.bridge.acq_done.connect(self._acq_done)
        self.bridge.status.connect(lambda t: self.acq_info.setText(t))

        left = QVBoxLayout()
        g = QGroupBox("Basler camera")
        f = QFormLayout(g)
        self.dev = QComboBox()
        b_ref = QPushButton("↻"); b_ref.setFixedWidth(32)
        b_ref.clicked.connect(self.refresh_devices)
        row = QHBoxLayout(); row.addWidget(self.dev, 1); row.addWidget(b_ref)
        self.b_open = QPushButton("Open")
        self.b_open.clicked.connect(self.toggle_open)
        self.info = QLabel("Closed")
        self.info.setWordWrap(True)
        f.addRow("Device", row)
        f.addRow(self.b_open)
        f.addRow(self.info)
        left.addWidget(g)

        g = QGroupBox("Settings")
        f = QFormLayout(g)
        self.exposure = dspin(20, 10_000_000, 10000, 0, 100, "µs")
        self.gain = dspin(0, 48, 0, 2, 0.5, "dB")
        self.pixfmt = QComboBox(); self.pixfmt.addItems(PIXEL_FORMATS)
        self.tsrc = QComboBox(); self.tsrc.addItems(TRIG_SOURCES)
        self.tact = QComboBox(); self.tact.addItems(ACTIVATIONS)
        self.tdelay = dspin(0, 1_000_000, 0, 0, 10, "µs")
        self.debounce = dspin(0, 10000, 10, 1, 1, "µs")
        self.oline = QComboBox(); self.oline.addItems(OUT_LINES)
        self.osrc = QComboBox(); self.osrc.addItems(OUT_SOURCES)
        self.rev_x = QCheckBox("Reverse X"); self.rev_y = QCheckBox("Reverse Y")
        self.fmt = QComboBox(); self.fmt.addItems(["tif", "png"])
        b_apply = QPushButton("Apply to camera")
        b_apply.clicked.connect(self.apply)
        self.chan_note = QLabel("Filter wheel active: exposure/gain per channel are set on the Filters tab.")
        self.chan_note.setWordWrap(True)
        self.chan_note.setStyleSheet("color:#e65100")
        self.chan_note.hide()
        f.addRow(self.chan_note)
        f.addRow("Exposure", self.exposure)
        f.addRow("Gain", self.gain)
        f.addRow("Pixel format", self.pixfmt)
        f.addRow("Trigger source", self.tsrc)
        f.addRow("Trigger edge", self.tact)
        f.addRow("Trigger delay", self.tdelay)
        f.addRow("Input debounce", self.debounce)
        f.addRow("Status output line", self.oline)
        f.addRow("Output signal", self.osrc)
        f.addRow(_pair(self.rev_x, self.rev_y))
        f.addRow("Save images as", self.fmt)
        f.addRow(b_apply)
        left.addWidget(g)

        g = QGroupBox("Acquisition run")
        f = QFormLayout(g)
        self.outdir = QLineEdit()
        b_dir = QPushButton("…"); b_dir.setFixedWidth(32)
        b_dir.clicked.connect(self.choose_dir)
        row2 = QHBoxLayout(); row2.addWidget(self.outdir, 1); row2.addWidget(b_dir)
        self.run_name = QLineEdit()
        self.run_name.setPlaceholderText("auto: plate_YYYYmmdd_HHMMSS")
        self.sw_trig = QCheckBox("Software trigger (test without MCU)")
        self.sw_trig.setToolTip("Single channel / per-position: fire triggers with 'PC test run' (Program tab).\n"
                                "One pass per channel: the PC also moves the stage (simulated MCU).")
        self.b_start = QPushButton("Start acquisition (wait for triggers)")
        self.b_start.setStyleSheet("font-weight:bold")
        self.b_stop = QPushButton("Stop acquisition")
        self.b_start.clicked.connect(self.start_acq)
        self.b_stop.clicked.connect(self.stop_acq)
        self.prog = QProgressBar()
        self.acq_info = QLabel()
        self.acq_info.setWordWrap(True)
        f.addRow("Output folder", row2)
        f.addRow("Run name", self.run_name)
        f.addRow(self.sw_trig)
        f.addRow(self.b_start)
        f.addRow(self.b_stop)
        f.addRow(self.prog)
        f.addRow(self.acq_info)
        left.addWidget(g)
        left.addStretch(1)

        right = QVBoxLayout()
        bar = QHBoxLayout()
        self.b_live = QPushButton("Live")
        self.b_live.setCheckable(True)
        self.b_live.toggled.connect(self.toggle_live)
        b_snap = QPushButton("Snap")
        b_snap.clicked.connect(self.snap)
        b_save = QPushButton("Save image…")
        b_save.clicked.connect(self.save_snapshot)
        self.cross = QCheckBox("Crosshair"); self.cross.setChecked(True)
        self.cross.toggled.connect(lambda on: (setattr(self.view, "crosshair", on), self.view.update()))
        for w in (self.b_live, b_snap, b_save, self.cross):
            bar.addWidget(w)
        bar.addStretch(1)
        self.view = ImageView()
        right.addLayout(bar)
        right.addWidget(self.view, 1)

        lay = QHBoxLayout(self)
        lw = QWidget(); lw.setLayout(left); lw.setMaximumWidth(430)
        lay.addWidget(lw)
        lay.addLayout(right, 1)

        for w in (self.exposure, self.gain, self.tdelay, self.debounce):
            w.valueChanged.connect(self._edited)
        for w in (self.pixfmt, self.tsrc, self.tact, self.oline, self.osrc, self.fmt):
            w.currentIndexChanged.connect(self._edited)
        for w in (self.rev_x, self.rev_y):
            w.toggled.connect(self._edited)
        self.outdir.editingFinished.connect(self._edited)

        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(250)
        self.ui_timer.timeout.connect(self._tick)
        # cameras are searched only on request (↻ / Open): loading the camera driver at
        # start-up would stop the whole GUI from opening if the driver is broken
        self.dev.addItem("(press ↻ to search for cameras)", "")
        self._enable(False)

    # ------------------------------------------------------------------ model
    def load(self, project):
        self._loading = True
        try:
            c = project.camera
            self.exposure.setValue(c.exposure_us); self.gain.setValue(c.gain_db)
            self.pixfmt.setCurrentText(c.pixel_format); self.tsrc.setCurrentText(c.trigger_source)
            self.tact.setCurrentText(c.trigger_activation); self.tdelay.setValue(c.trigger_delay_us)
            self.debounce.setValue(c.debounce_us); self.oline.setCurrentText(c.output_line)
            self.osrc.setCurrentText(c.output_source); self.rev_x.setChecked(c.reverse_x)
            self.rev_y.setChecked(c.reverse_y); self.fmt.setCurrentText(c.image_format)
            self.outdir.setText(c.output_dir or str(Path.home() / "WellScan"))
            self.update_channel_mode(project)
        finally:
            self._loading = False

    def store(self, project):
        c = project.camera
        c.exposure_us, c.gain_db = self.exposure.value(), self.gain.value()
        c.pixel_format, c.trigger_source = self.pixfmt.currentText(), self.tsrc.currentText()
        c.trigger_activation, c.trigger_delay_us = self.tact.currentText(), self.tdelay.value()
        c.debounce_us, c.output_line, c.output_source = self.debounce.value(), self.oline.currentText(), \
            self.osrc.currentText()
        c.reverse_x, c.reverse_y = self.rev_x.isChecked(), self.rev_y.isChecked()
        c.image_format, c.output_dir = self.fmt.currentText(), self.outdir.text().strip()
        if self.cam.is_open and self.dev.currentData():
            c.serial = self.dev.currentData()

    def _edited(self, *_):
        if not self._loading:
            self.changed.emit()

    # ------------------------------------------------------------------ device
    def refresh_devices(self):
        self.dev.clear()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            devices = BaslerCamera.list_devices()
        except Exception as e:
            devices = None
            QApplication.restoreOverrideCursor()
            log.error("Camera search failed: %s", e)
            QMessageBox.critical(self, "Camera", str(e))
        else:
            QApplication.restoreOverrideCursor()
        for label, serial in devices or []:
            self.dev.addItem(label, serial)
        if self.dev.count() == 0:
            self.dev.addItem("(no camera found)", "")

    def _enable(self, on):
        for w in (self.b_live, self.b_start, self.b_stop):
            w.setEnabled(on)

    def toggle_open(self):
        if self.cam.is_open:
            self.stop_acq()
            self.b_live.setChecked(False)
            self.cam.close()
            self.b_open.setText("Open")
            self.info.setText("Closed")
            self._enable(False)
            self.main.set_camera_status("Camera: closed")
            return
        try:
            info = self.cam.open(self.dev.currentData() or "")
        except Exception as e:
            QMessageBox.critical(self, "Camera", f"Could not open camera:\n{e}")
            return
        self.b_open.setText("Close")
        self.info.setText(info)
        self._enable(True)
        self.main.set_camera_status("Camera: " + info.split(" (")[0])
        self.apply()

    def apply(self):
        if not self.cam.is_open:
            return
        if self.run is not None and self.run.active:
            QMessageBox.warning(self, "Camera", "Stop the acquisition before changing camera settings")
            return
        self.main.sync_from_ui()
        o = self.main.project.optics
        live = self.b_live.isChecked()
        if live:
            self.cam.stop()
        warns = self.cam.apply_geometry(o.binning, o.roi_w, o.roi_h)
        warns += self.cam.apply(self.main.project.camera, triggered=not live)
        w, h = self.cam.get("Width"), self.cam.get("Height")
        exp_w, exp_h = o.image_size_px()
        if (w, h) != (exp_w, exp_h):
            log.warning("Camera delivers %sx%s px but the optics model expects %dx%d - adjust sensor/ROI on the "
                        "Plate tab", w, h, exp_w, exp_h)
        if live:
            self.cam.start(self._on_live, triggered=False, live=True)
        log.info("Camera settings applied%s", f" ({len(warns)} warnings)" if warns else "")

    # ------------------------------------------------------------------ preview
    def _on_live(self, img, fn, ts):
        now = time.time()
        if now - self._last_show > 0.1:      # ~10 fps GUI refresh
            self._last_show = now
            self.bridge.frame.emit(img, f"live #{fn}  min {img.min()} max {img.max()}")

    def _show(self, img, info):
        self._last_img = img
        self.view.set_image(img, info)

    def toggle_live(self, on):
        if not self.cam.is_open:
            return
        if self.run is not None and self.run.active:
            self.b_live.setChecked(False)
            return
        if on:
            self.cam.set("TriggerMode", "Off")
            self.cam.start(self._on_live, triggered=False, live=True)
        else:
            self.cam.stop()

    def snap(self):
        if not self.cam.is_open:
            return
        self.b_live.setChecked(False)
        try:
            img = self.cam.grab_one()
            self._show(img, f"snap {img.shape[1]}x{img.shape[0]} {img.dtype}  max {img.max()}")
        except Exception as e:
            QMessageBox.critical(self, "Snap", str(e))

    def save_snapshot(self):
        if self._last_img is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save image", "snapshot.tif", "TIFF (*.tif);;PNG (*.png)")
        if path:
            save_image(Path(path), self._last_img)

    # ------------------------------------------------------------------ acquisition
    def choose_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Output folder", self.outdir.text())
        if d:
            self.outdir.setText(d)
            self._edited()

    def software_mode_active(self) -> bool:
        return (self.run is not None and self.run.active and self.sw_trig.isChecked()
                and not isinstance(self.run, MultiPassRun))

    def update_channel_mode(self, project):
        multi = project.wheel.mode != "none"
        self.chan_note.setVisible(multi)
        self.exposure.setEnabled(not multi)
        self.gain.setEnabled(not multi)
        if project.wheel.mode == "per_pass" and len(project.wheel.active_channels()) > 0:
            self.b_start.setText("Start multi-pass run (PC changes filters)")
        else:
            self.b_start.setText("Start acquisition (wait for triggers)")

    def start_acq(self):
        if not self.cam.is_open:
            return
        self.main.sync_from_ui()
        pts = list(self.main.points)
        if not pts:
            QMessageBox.warning(self, "Acquisition", "No scan positions")
            return
        self.b_live.setChecked(False)
        name = self.run_name.text().strip() or dt.datetime.now().strftime("plate_%Y%m%d_%H%M%S")
        run_dir = Path(self.outdir.text().strip() or Path.home() / "WellScan") / name
        if (run_dir / "manifest.json").exists():
            if QMessageBox.question(self, "Acquisition", f"{run_dir} exists. Overwrite?") != QMessageBox.Yes:
                return
        project = self.main.project
        if project.focus.enabled and project.focus.move_before_scan and not self.main.focus.connected:
            QMessageBox.warning(self, "Acquisition", "Connect the Z stage first (Stage tab), or untick "
                                                     "'Use Z stage' there")
            return
        on_done = lambda s, n: self.bridge.acq_done.emit(s, n)
        if project.wheel.mode == "per_pass":
            simulate = self.sw_trig.isChecked()
            if not self.main.wheel.connected:
                QMessageBox.warning(self, "Acquisition", "Connect the filter wheel first (Filters tab)")
                return
            if not self.main.stage.connected:
                QMessageBox.warning(self, "Acquisition", "Connect the stage: the PC re-arms it for every pass")
                return
            self.main.stage.cfg = project.zaber
            if not simulate and QMessageBox.question(
                    self, "Multi-pass run",
                    "Has the XY sequence been programmed into the controller (Program tab ①) and is the MCU "
                    "running?") != QMessageBox.Yes:
                return
            self.run = MultiPassRun(self.main.stage, self.main.wheel, self.cam, project, pts, run_dir,
                                    on_frame=self._acq_frame, on_done=on_done,
                                    on_status=self.bridge.status.emit, simulate_mcu=simulate,
                                    focus=self.main.focus)
            n_frames = len(self.run.frames)
        else:
            if focus_in_use(self.main.focus, project):
                try:
                    QApplication.setOverrideCursor(Qt.WaitCursor)
                    self.main.focus.go_focus(z=scan_focus_z(project))
                except Exception as e:
                    QMessageBox.critical(self, "Acquisition", f"Z move to focus failed: {e}")
                    return
                finally:
                    QApplication.restoreOverrideCursor()
            self.run = AcquisitionRun(self.cam, project, pts, run_dir, on_frame=self._acq_frame, on_done=on_done)
            n_frames = len(self.run.frames)
        try:
            self.run.start() if isinstance(self.run, MultiPassRun) else \
                self.run.start(software_trigger=self.sw_trig.isChecked())
        except Exception as e:
            QMessageBox.critical(self, "Acquisition", str(e))
            self.run = None
            return
        self.prog.setMaximum(n_frames)
        self.prog.setValue(0)
        self.acq_info.setText(f"Waiting for {n_frames} triggers → {run_dir}")
        self.main.last_run_dir = str(run_dir)
        self.b_start.setEnabled(False)
        self.ui_timer.start()

    def _acq_frame(self, img, n, point):
        now = time.time()
        if now - self._last_show > 0.25:
            self._last_show = now
            fr = self.run.frames[n - 1] if self.run is not None and n - 1 < len(self.run.frames) else None
            ch = f" {fr.channel_name}" if fr is not None and fr.channel_name else ""
            self.bridge.frame.emit(img, f"{n}: {point.well or 'area'} r{point.tile_row} c{point.tile_col}{ch}")

    def _tick(self):
        if self.run is not None:
            self.prog.setValue(self.run.received)

    def _acq_done(self, saved, total):
        self.ui_timer.stop()
        self.prog.setValue(self.run.received if self.run else saved)
        self.b_start.setEnabled(True)
        err = getattr(self.run, "error", None)
        msg = f"Run finished: {saved}/{total} images saved." + (f" ({err})" if err else "")
        if saved < total:
            msg += " (incomplete)"
        self.acq_info.setText(msg)
        self.main.stitch_tab.set_run_dir(self.main.last_run_dir)

    def stop_acq(self):
        if self.run is None or not self.run.active:
            return
        if isinstance(self.run, MultiPassRun):
            self.run.cancel()
        else:
            run_async(self.run.finish)


def _pair(a, b):
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.addWidget(a)
    l.addWidget(b)
    return w
