"""Tab 3: generate the coordinate list and store the MCU-paced sequence on the Zaber controller."""
from __future__ import annotations

import csv
import logging
import time

from PySide6.QtCore import Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QCheckBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                               QMessageBox, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from ..core.estimate import estimate_run_s
from ..core.scan import build_frames, out_of_range, path_length_mm
from ..hw.zaber_stage import build_ops, describe_program, stream_command_count
from .widgets import dspin, ispin, run_async

log = logging.getLogger("wellscan")


class ProgramTab(QWidget):
    changed = Signal()

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._loading = False
        self._test_stop = False

        left = QVBoxLayout()
        g = QGroupBox("MCU handshake (Zaber digital IO)")
        f = QFormLayout(g)
        self.di_step = ispin(1, 16, 1)
        self.do_ready = ispin(1, 16, 1)
        self.do_done = ispin(0, 16, 2)
        self.do_done.setSpecialValueText("unused")
        self.settle = dspin(0, 10000, 50, 0, 10, "ms")
        self.speed = dspin(0.1, 500, 40, 2, 5, "mm/s")
        self.accel = dspin(1, 20000, 400, 0, 50, "mm/s²")
        self.park = QCheckBox("Move to park position at the end")
        self.park_x = dspin(-1000, 1000, 0, 3, 1, "mm")
        self.park_y = dspin(-1000, 1000, 0, 3, 1, "mm")
        self.stream_no = ispin(1, 8, 1)
        self.buffer_no = ispin(1, 100, 1)
        f.addRow("DI: step request from MCU", self.di_step)
        f.addRow("DO: in-position to MCU", self.do_ready)
        f.addRow("DO: sequence done to MCU", self.do_done)
        f.addRow("Settle time", self.settle)
        f.addRow("Max speed", self.speed)
        f.addRow("Acceleration", self.accel)
        f.addRow(self.park)
        f.addRow("Park X / Y", _pair(self.park_x, self.park_y))
        f.addRow("Stream / buffer #", _pair(self.stream_no, self.buffer_no))
        left.addWidget(g)

        g = QGroupBox("Stand-alone start (experimental)")
        f = QFormLayout(g)
        self.arm_di = ispin(0, 16, 0)
        self.arm_di.setSpecialValueText("off")
        self.trig_no = ispin(1, 32, 1)
        b_it = QPushButton("Install start trigger")
        b_rt = QPushButton("Remove trigger")
        b_it.clicked.connect(self.install_trigger)
        b_rt.clicked.connect(self.remove_trigger)
        f.addRow("DI rising edge starts sequence", self.arm_di)
        f.addRow("Device trigger #", self.trig_no)
        f.addRow(_pair(b_it, b_rt))
        note = QLabel("Lets the MCU start the stored sequence without the PC. Verify on your firmware.")
        note.setWordWrap(True)
        note.setStyleSheet("color:gray")
        f.addRow(note)
        left.addWidget(g)

        g = QGroupBox("Controller")
        v = QVBoxLayout(g)
        self.b_prog = QPushButton("① Program sequence into controller")
        self.b_arm = QPushButton("② Arm (controller waits for MCU)")
        self.b_disarm = QPushButton("Stop / disarm")
        self.b_test = QPushButton("PC test run (no MCU)")
        self.test_dwell = dspin(0, 10000, 300, 0, 50, "ms")
        self.b_prog.clicked.connect(self.program)
        self.b_arm.clicked.connect(self.arm)
        self.b_disarm.clicked.connect(self.disarm)
        self.b_test.clicked.connect(self.test_run)
        self.progress = QProgressBar()
        self.status = QLabel("")
        self.status.setWordWrap(True)
        v.addWidget(self.b_prog)
        v.addWidget(self.b_arm)
        v.addWidget(self.b_disarm)
        row = QHBoxLayout(); row.addWidget(self.b_test); row.addWidget(QLabel("dwell")); row.addWidget(self.test_dwell)
        v.addLayout(row)
        v.addWidget(self.progress)
        v.addWidget(self.status)
        left.addWidget(g)
        left.addStretch(1)

        right = QVBoxLayout()
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        right.addWidget(self.summary)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["#", "Well", "Tile r", "Tile c", "Plate x", "Plate y",
                                              "Stage X / Y (mm)"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        right.addWidget(self.table, 1)
        row = QHBoxLayout()
        b_csv = QPushButton("Export coordinates (CSV)")
        b_txt = QPushButton("Export program listing")
        b_csv.clicked.connect(self.export_csv)
        b_txt.clicked.connect(self.export_listing)
        row.addWidget(b_csv); row.addWidget(b_txt); row.addStretch(1)
        right.addLayout(row)

        lay = QHBoxLayout(self)
        lw = QWidget(); lw.setLayout(left); lw.setMaximumWidth(440)
        lay.addWidget(lw)
        lay.addLayout(right, 1)

        for w in (self.di_step, self.do_ready, self.do_done, self.stream_no, self.buffer_no, self.arm_di,
                  self.trig_no, self.settle, self.speed, self.accel, self.park_x, self.park_y):
            w.valueChanged.connect(self._edited)
        self.park.toggled.connect(self._edited)

    # ------------------------------------------------------------------ model
    def load(self, project):
        self._loading = True
        try:
            z = project.zaber
            self.di_step.setValue(z.di_step); self.do_ready.setValue(z.do_ready); self.do_done.setValue(z.do_done)
            self.settle.setValue(z.settle_ms); self.speed.setValue(z.speed_mm_s); self.accel.setValue(z.accel_mm_s2)
            self.park.setChecked(z.park_after); self.park_x.setValue(z.park_x); self.park_y.setValue(z.park_y)
            self.stream_no.setValue(z.stream_number); self.buffer_no.setValue(z.buffer_number)
            self.arm_di.setValue(z.arm_trigger_di); self.trig_no.setValue(z.trigger_number)
        finally:
            self._loading = False

    def store(self, project):
        z = project.zaber
        z.di_step, z.do_ready, z.do_done = self.di_step.value(), self.do_ready.value(), self.do_done.value()
        z.settle_ms, z.speed_mm_s, z.accel_mm_s2 = self.settle.value(), self.speed.value(), self.accel.value()
        z.park_after, z.park_x, z.park_y = self.park.isChecked(), self.park_x.value(), self.park_y.value()
        z.stream_number, z.buffer_number = self.stream_no.value(), self.buffer_no.value()
        z.arm_trigger_di, z.trigger_number = self.arm_di.value(), self.trig_no.value()

    def _edited(self, *_):
        if not self._loading:
            self.changed.emit()

    def refresh(self, project, points):
        bad = {p.index for p in out_of_range(points, project.calib)}
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(points))
        red = QColor("#ffcdd2")
        for i, p in enumerate(points):
            vals = (str(p.index), p.well or "-", str(p.tile_row), str(p.tile_col), f"{p.plate_x:.3f}",
                    f"{p.plate_y:.3f}", f"{p.stage_x:.4f} / {p.stage_y:.4f}")
            for c, v in enumerate(vals):
                it = self.table.item(i, c)
                if it is None:
                    it = QTableWidgetItem()
                    self.table.setItem(i, c, it)
                it.setText(v)
                it.setBackground(red if p.index in bad else QColor(0, 0, 0, 0))
        self.table.setUpdatesEnabled(True)
        z, w = project.zaber, project.wheel
        frames = build_frames(points, w)
        t = estimate_run_s(project, points, frames)
        n_cmd = stream_command_count(len(points), z, build_ops(points, z, frames, w)) if points else 0
        n_ch = len(w.active_channels())
        txt = (f"<b>{len(points)}</b> positions · <b>{len(frames)}</b> frames · {n_cmd} stream commands · "
               f"path {path_length_mm(points):.0f} mm · est. run ≈ {t / 60:.1f} min")
        if w.mode == "per_pass" and n_ch > 1:
            txt += (f"<br>Filter wheel: the XY sequence is stored once and run {n_ch}× - start the run from "
                    f"the Camera tab (the PC changes filters and re-arms between passes).")
        elif w.mode == "per_position" and n_ch > 1:
            txt += f"<br>Filter wheel (axis {w.axis}) moves inside the stored sequence: {n_ch} frames per position."
        if n_cmd > 4000:
            txt += (f"<br><span style='color:#e65100'>{n_cmd} commands is a large program - if the controller "
                    f"rejects it, select fewer wells or use one pass per channel.</span>")
        if bad:
            txt += (f"<br><span style='color:#c62828'><b>{len(bad)} positions outside the stage travel limits</b> "
                    f"(red rows) - check calibration / plate placement.</span>")
        self.summary.setText(txt)
        self._bad = bool(bad)

    # ------------------------------------------------------------------ export
    def export_csv(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export coordinates", "scan_points.csv", "CSV (*.csv)")
        if not path:
            return
        with open(path, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["index", "well", "tile_row", "tile_col", "plate_x_mm", "plate_y_mm", "stage_x_mm",
                        "stage_y_mm"])
            for p in self.main.points:
                w.writerow([p.index, p.well, p.tile_row, p.tile_col, f"{p.plate_x:.4f}", f"{p.plate_y:.4f}",
                            f"{p.stage_x:.4f}", f"{p.stage_y:.4f}"])
        log.info("Exported %d points to %s", len(self.main.points), path)

    def export_listing(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export program listing", "zaber_program.txt", "Text (*.txt)")
        if not path:
            return
        with open(path, "w") as fh:
            pr = self.main.project
            fh.write(describe_program(self.main.points, pr.zaber, self.main.frames, pr.wheel))
        log.info("Program listing written to %s", path)

    # ------------------------------------------------------------------ controller
    def _check(self) -> bool:
        if not self.main.stage.connected:
            QMessageBox.warning(self, "Program", "Connect to the Zaber controller first (Stage tab)")
            return False
        if not self.main.points:
            QMessageBox.warning(self, "Program", "No scan positions - select wells on the Plate tab")
            return False
        if getattr(self, "_bad", False):
            QMessageBox.critical(self, "Program", "Some positions are outside the stage travel limits.")
            return False
        return True

    def program(self):
        self.main.sync_from_ui()
        if not self._check():
            return
        self.main.stage.cfg = self.main.project.zaber
        pts = list(self.main.points)
        self.b_prog.setEnabled(False)
        self.status.setText("Programming ...")
        t0 = time.time()

        def done(n):
            self.b_prog.setEnabled(True)
            self.status.setText(f"Stored {len(pts)} positions ({n} commands) in buffer "
                                f"{self.main.project.zaber.buffer_number} in {time.time() - t0:.1f} s.")
            log.info(self.status.text())

        def err(msg):
            self.b_prog.setEnabled(True)
            self.status.setText("Programming failed")
            log.error("Programming failed: %s", msg)
            QMessageBox.critical(self, "Program", msg + "\n\nIf the buffer is full, reduce the number of "
                                 "positions (fewer wells / less overlap / lower magnification).")

        frames, wheel = list(self.main.frames), self.main.project.wheel
        run_async(self.main.stage.program_sequence, pts, frames=frames, wheel=wheel, on_done=done, on_error=err,
                  on_progress=lambda a, b, s: (self.progress.setMaximum(b), self.progress.setValue(a)))

    def arm(self):
        self.main.sync_from_ui()
        if not self.main.stage.connected:
            QMessageBox.warning(self, "Arm", "Connect to the Zaber controller first")
            return
        self.main.stage.cfg = self.main.project.zaber
        try:
            self.main.stage.arm(self.main.project.wheel)
        except Exception as e:
            QMessageBox.critical(self, "Arm", str(e))
            return
        self.status.setText(f"ARMED - controller waits for DI{self.main.project.zaber.di_step} from the MCU. "
                            "IO states are shown on the Stage tab.")

    def disarm(self):
        self._test_stop = True
        try:
            self.main.stage.stop()
            self.status.setText("Stopped")
            log.info("Sequence stopped / disarmed")
        except Exception as e:
            log.error("Stop failed: %s", e)

    def install_trigger(self):
        self.main.sync_from_ui()
        z = self.main.project.zaber
        if not self.main.stage.connected or z.arm_trigger_di <= 0:
            QMessageBox.warning(self, "Trigger", "Connect the controller and choose a DI channel first")
            return
        self.main.stage.cfg = z
        try:
            self.main.stage.setup_arm_trigger(self.main.project.wheel)
            self.status.setText(f"Trigger {z.trigger_number}: DI{z.arm_trigger_di} rising starts buffer "
                                f"{z.buffer_number}")
        except Exception as e:
            QMessageBox.critical(self, "Trigger", f"Firmware rejected the trigger: {e}")

    def remove_trigger(self):
        if self.main.stage.connected:
            try:
                self.main.stage.cfg = self.main.project.zaber
                self.main.stage.clear_arm_trigger()
                self.status.setText("Trigger removed")
            except Exception as e:
                QMessageBox.critical(self, "Trigger", str(e))

    def test_run(self):
        """Move through all positions from the PC; fire a software trigger if acquisition is running
        with 'software trigger' enabled. Useful to check positions/images before wiring the MCU."""
        self.main.sync_from_ui()
        if not self._check():
            return
        stage, pts, frames = self.main.stage, list(self.main.points), list(self.main.frames)
        by_index = {p.index: p for p in pts}
        wheel_cfg = self.main.project.wheel
        chans = wheel_cfg.active_channels()
        wheel = self.main.wheel if wheel_cfg.mode != "none" else None
        if wheel is not None and not wheel.connected:
            QMessageBox.warning(self, "Test run", "Connect the filter wheel first (Filters tab)")
            return
        camera = self.main.camera
        dwell = self.test_dwell.value() / 1000.0
        settle = self.main.project.zaber.settle_ms / 1000.0
        sw_trigger = self.main.camera_tab.software_mode_active()   # read on the GUI thread
        if not sw_trigger:
            log.info("Test run without capture (start an acquisition with 'Software trigger' to capture)")
        self._test_stop = False

        def run(progress):
            cur_point, cur_filter = None, None
            for i, f in enumerate(frames):        # same order as the real run (positions x channels)
                if self._test_stop:
                    return "stopped"
                p = by_index[f.point]
                if p.index != cur_point:
                    stage.move_abs(p.stage_x, p.stage_y)
                    cur_point = p.index
                    time.sleep(settle)
                if wheel is not None and f.filter_index != cur_filter:
                    wheel.move_to(f.filter_index)
                    cur_filter = f.filter_index
                    time.sleep(wheel_cfg.settle_ms / 1000.0)
                    if camera.is_open and not camera.get("SequencerMode") == "On":
                        c = chans[f.channel]
                        camera.set_exposure_gain(c.exposure_us, c.gain_db)
                if sw_trigger:
                    camera.software_trigger()
                time.sleep(dwell)
                progress(i + 1, len(frames), p.well)
            return "done"

        self.status.setText("PC test run ...")
        run_async(run, on_done=lambda r: self.status.setText(f"Test run {r}"),
                  on_error=lambda m: QMessageBox.critical(self, "Test run", m),
                  on_progress=lambda a, b, s: (self.progress.setMaximum(b), self.progress.setValue(a)))


def _pair(a, b):
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.addWidget(a)
    l.addWidget(b)
    return w
