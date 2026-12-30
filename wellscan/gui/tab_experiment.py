"""Tab 7: time-lapse experiment - well names, duration / interval, time stamp, videos."""
from __future__ import annotations

import csv
import datetime as dt
import logging
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar,
                               QPushButton, QScrollArea, QSplitter, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ..core.estimate import estimate_run_s
from ..core.plate import parse_well_name, row_label, well_name
from ..core.scan import out_of_range, selected_wells
from ..core.timelapse import EXPERIMENT_FILE, make_videos
from ..hw.mcu import McuLink
from ..hw.timelapse_run import TimeLapseRun
from ..hw.zaber_stage import list_serial_ports
from .widgets import ImageView, dspin, ispin, run_async

log = logging.getLogger(__name__)

TRIGGERS = [("MCU via USB serial (PC sends 'S' at every time point)", "mcu_serial"),
            ("MCU START button pressed by hand at every time point", "manual"),
            ("Simulate (PC moves the stage, software trigger - test without MCU)", "simulate")]
CORNERS = ["top-left", "top-right", "bottom-left", "bottom-right"]


class _Bridge(QObject):
    status = Signal(str)
    progress = Signal(int, int)
    frame = Signal(object, str)
    done = Signal(str)


class _LocationDelegate(QStyledItemDelegate):
    """Empty cells show the well location in grey: that is the name used when none is typed."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if not (index.data() or "").strip():
            option.text = well_name(index.row(), index.column())
            option.palette.setColor(option.palette.ColorRole.Text, QColor(150, 150, 150))


class WellNameTable(QTableWidget):
    edited = Signal()

    def __init__(self):
        super().__init__()
        self.setItemDelegate(_LocationDelegate(self))
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.verticalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.setMinimumHeight(260)
        self.itemChanged.connect(lambda *_: self.edited.emit())

    def set_plate(self, rows: int, cols: int, names: dict, selected: set):
        self.blockSignals(True)
        self.clear()
        self.setRowCount(rows)
        self.setColumnCount(cols)
        self.setHorizontalHeaderLabels([str(c + 1) for c in range(cols)])
        self.setVerticalHeaderLabels([row_label(r) for r in range(rows)])
        for r in range(rows):
            for c in range(cols):
                w = well_name(r, c)
                it = QTableWidgetItem(names.get(w, ""))
                it.setToolTip(f"{w}{' (scanned)' if (r, c) in selected else ' (not scanned)'}")
                if (r, c) not in selected:
                    it.setBackground(QColor(235, 235, 235))
                self.setItem(r, c, it)
        self.blockSignals(False)

    def names(self) -> dict:
        out = {}
        for r in range(self.rowCount()):
            for c in range(self.columnCount()):
                it = self.item(r, c)
                t = (it.text() if it else "").strip()
                if t:
                    out[well_name(r, c)] = t
        return out

    def set_names(self, names: dict):
        self.blockSignals(True)
        for r in range(self.rowCount()):
            for c in range(self.columnCount()):
                self.item(r, c).setText(names.get(well_name(r, c), ""))
        self.blockSignals(False)
        self.edited.emit()

    def keyPressEvent(self, ev):
        """Ctrl+V pastes a block copied from Excel; Delete clears the selected cells."""
        if ev.matches(QKeySequence.Paste):
            text = QApplication.clipboard().text()
            r0, c0 = max(self.currentRow(), 0), max(self.currentColumn(), 0)
            self.blockSignals(True)
            for dr, line in enumerate(text.rstrip("\r\n").splitlines()):
                for dc, val in enumerate(line.split("\t")):
                    r, c = r0 + dr, c0 + dc
                    if r < self.rowCount() and c < self.columnCount():
                        self.item(r, c).setText(val.strip())
            self.blockSignals(False)
            self.edited.emit()
            return
        if ev.key() in (Qt.Key_Delete, Qt.Key_Backspace) and self.state() != QAbstractItemView.EditingState:
            self.blockSignals(True)
            for it in self.selectedItems():
                it.setText("")
            self.blockSignals(False)
            self.edited.emit()
            return
        super().keyPressEvent(ev)


class ExperimentTab(QWidget):
    changed = Signal()

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._loading = False
        self.run: TimeLapseRun | None = None
        self.mcu = McuLink()
        self.bridge = _Bridge()
        self.bridge.status.connect(self._status)
        self.bridge.progress.connect(self._progress)
        self.bridge.frame.connect(lambda img, s: self.view.set_image(img, s))
        self.bridge.done.connect(self._done)
        self._video_cancel = threading.Event()
        self._plate_shape = None

        # ---------------------------------------------------------- left: well names
        left = QVBoxLayout()
        g = QGroupBox("Well names")
        v = QVBoxLayout(g)
        hint = QLabel("Type a name into a well. Empty wells use their location (grey) as name. "
                      "Ctrl+V pastes a block copied from Excel, Delete clears. Grey background = not scanned.")
        hint.setWordWrap(True)
        v.addWidget(hint)
        self.table = WellNameTable()
        self.table.edited.connect(self._edited)
        v.addWidget(self.table, 1)
        row = QHBoxLayout()
        for text, fn in (("Import CSV…", self.import_csv), ("Export CSV…", self.export_csv),
                         ("Clear all", lambda: self.table.set_names({}))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)
        left.addWidget(g, 3)
        self.view = ImageView()
        self.view.setMinimumHeight(180)
        left.addWidget(self.view, 2)

        # ---------------------------------------------------------- right: settings
        right = QVBoxLayout()
        g = QGroupBox("Duration")
        f = QFormLayout(g)
        self.exp_name = QLineEdit()
        self.exp_name.setPlaceholderText("auto: timelapse_YYYYmmdd_HHMMSS")
        self.duration = dspin(0, 10000, 24, 2, 1, " h")
        self.interval = dspin(0.1, 100000, 30, 1, 5, " min")
        self.delay = dspin(0, 100000, 0, 1, 5, " min")
        self.plan_info = QLabel()
        self.plan_info.setWordWrap(True)
        f.addRow("Experiment name", self.exp_name)
        f.addRow("Duration", self.duration)
        f.addRow("Interval (start to start)", self.interval)
        f.addRow("Start delay", self.delay)
        f.addRow(self.plan_info)
        right.addWidget(g)

        g = QGroupBox("Trigger")
        f = QFormLayout(g)
        self.trigger = QComboBox()
        for text, key in TRIGGERS:
            self.trigger.addItem(text, key)
        self.mcu_port = QComboBox()
        self.mcu_port.setEditable(True)
        b_ports = QPushButton("↻"); b_ports.setFixedWidth(32)
        b_ports.clicked.connect(self.refresh_ports)
        prow = QHBoxLayout(); prow.addWidget(self.mcu_port, 1); prow.addWidget(b_ports)
        self.trig_info = QLabel()
        self.trig_info.setWordWrap(True)
        f.addRow(self.trigger)
        f.addRow("MCU serial port", prow)
        f.addRow(self.trig_info)
        right.addWidget(g)

        g = QGroupBox("After every time point")
        f = QFormLayout(g)
        self.stitch_each = QCheckBox("Stitch the wells (in the background)")
        self.delete_tiles = QCheckBox("Delete the raw tiles after successful stitching")
        self.delete_tiles.setToolTip("Only deleted when every well of the time point was stitched. The manifest "
                                     "and the stitched images are kept; the time point cannot be re-stitched.")
        self.save_stamped = QCheckBox("Also save time-stamped JPEG copies (stitched/stamped/)")
        f.addRow(self.stitch_each)
        f.addRow(self.delete_tiles)
        f.addRow(self.save_stamped)
        right.addWidget(g)

        g = QGroupBox("Focus drift correction (Z stage)")
        f = QFormLayout(g)
        self.af_tp = QCheckBox("Autofocus before every time point")
        self.af_tp.setToolTip("Corrects slow focus drift (temperature, evaporation): autofocus at the reference "
                              "well, then shift the focus position (and focus map) by the change.")
        self.af_well = QLineEdit()
        self.af_well.setPlaceholderText("first scanned well")
        self.af_tp_range = dspin(5, 1000, 30, 0, 5, " µm")
        f.addRow(self.af_tp)
        f.addRow("Reference well", self.af_well)
        f.addRow("Search ±", self.af_tp_range)
        right.addWidget(g)

        g = QGroupBox("Time stamp")
        f = QFormLayout(g)
        self.st_elapsed = QCheckBox("Elapsed time (T+hh:mm)")
        self.st_clock = QCheckBox("Date and clock time")
        self.st_name = QCheckBox("Well name")
        self.st_pos = QComboBox(); self.st_pos.addItems(CORNERS)
        self.st_size = dspin(1, 20, 4, 1, 0.5, " % of height")
        f.addRow(self.st_elapsed)
        f.addRow(self.st_clock)
        f.addRow(self.st_name)
        f.addRow("Position", self.st_pos)
        f.addRow("Text size", self.st_size)
        right.addWidget(g)

        g = QGroupBox("Time-lapse videos")
        f = QFormLayout(g)
        self.make_videos = QCheckBox("Make videos when the experiment ends")
        self.v_well = QCheckBox("One video per well")
        self.v_plate = QCheckBox("Whole-plate video (all wells)")
        self.v_fps = dspin(0.5, 60, 10, 1, 1, " fps")
        self.v_well_px = ispin(64, 4096, 720, " px")
        self.v_plate_px = ispin(32, 1024, 200, " px / well")
        self.v_fmt = QComboBox(); self.v_fmt.addItems(["mp4", "avi"])
        b_vid = QPushButton("Make videos from an experiment folder…")
        b_vid.clicked.connect(self.videos_from_folder)
        f.addRow(self.make_videos)
        f.addRow(self.v_well)
        f.addRow(self.v_plate)
        f.addRow("Frame rate", self.v_fps)
        f.addRow("Well video size", self.v_well_px)
        f.addRow("Plate video well size", self.v_plate_px)
        f.addRow("Format", self.v_fmt)
        f.addRow(b_vid)
        right.addWidget(g)

        g = QGroupBox("Run")
        v = QVBoxLayout(g)
        self.b_start = QPushButton("Start time-lapse")
        self.b_start.setStyleSheet("font-weight:bold")
        self.b_start.clicked.connect(self.start)
        self.b_stop = QPushButton("Stop")
        self.b_stop.setEnabled(False)
        self.b_stop.clicked.connect(self.stop)
        self.prog = QProgressBar()
        self.state = QLabel("Idle")
        self.state.setWordWrap(True)
        for w in (self.b_start, self.b_stop, self.prog, self.state):
            v.addWidget(w)
        right.addWidget(g)
        right.addStretch(1)

        rw = QWidget(); rw.setLayout(right)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(rw)
        lw = QWidget(); lw.setLayout(left)
        split = QSplitter()
        split.addWidget(lw)
        split.addWidget(scroll)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        lay = QHBoxLayout(self)
        lay.addWidget(split)

        for w in (self.duration, self.interval, self.delay, self.st_size, self.v_fps, self.v_well_px,
                  self.v_plate_px):
            w.valueChanged.connect(self._edited)
        for w in (self.stitch_each, self.delete_tiles, self.save_stamped, self.st_elapsed, self.st_clock,
                  self.st_name, self.make_videos, self.v_well, self.v_plate):
            w.toggled.connect(self._edited)
        for w in (self.trigger, self.st_pos, self.v_fmt):
            w.currentIndexChanged.connect(self._edited)
        self.mcu_port.currentTextChanged.connect(self._edited)
        self.af_tp.toggled.connect(self._edited)
        self.af_tp_range.valueChanged.connect(self._edited)
        self.af_well.editingFinished.connect(self._edited)
        self.exp_name.editingFinished.connect(self._edited)
        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._update_eta)
        self.refresh_ports()

    # ------------------------------------------------------------------ project
    def load(self, project):
        self._loading = True
        try:
            e = project.experiment
            self.exp_name.setText(e.name)
            self.duration.setValue(e.duration_h)
            self.interval.setValue(e.interval_min)
            self.delay.setValue(e.start_delay_min)
            i = self.trigger.findData(e.trigger)
            self.trigger.setCurrentIndex(max(i, 0))
            if e.mcu_port:
                self.mcu_port.setCurrentText(e.mcu_port)
            self.stitch_each.setChecked(e.stitch_each)
            self.delete_tiles.setChecked(e.delete_tiles)
            self.save_stamped.setChecked(e.save_stamped)
            self.st_elapsed.setChecked(e.stamp_elapsed)
            self.st_clock.setChecked(e.stamp_clock)
            self.st_name.setChecked(e.stamp_name)
            self.st_pos.setCurrentText(e.stamp_position)
            self.st_size.setValue(e.stamp_size_pct)
            self.make_videos.setChecked(e.make_videos)
            self.v_well.setChecked(e.video_per_well)
            self.v_plate.setChecked(e.video_plate)
            self.v_fps.setValue(e.video_fps)
            self.v_well_px.setValue(e.video_well_px)
            self.v_plate_px.setValue(e.video_plate_px)
            self.v_fmt.setCurrentText(e.video_format)
            fz = project.focus
            self.af_tp.setChecked(fz.af_timepoint); self.af_well.setText(fz.af_well)
            self.af_tp_range.setValue(fz.af_timepoint_range_um)
            self._plate_shape = None
            self._names = dict(e.well_names)
            self.table.setRowCount(0)          # new project: do not keep the old table's names
            self._sync_table(project)
        finally:
            self._loading = False

    def store(self, project):
        e = project.experiment
        e.name = self.exp_name.text().strip()
        e.duration_h, e.interval_min, e.start_delay_min = self.duration.value(), self.interval.value(), \
            self.delay.value()
        e.trigger = self.trigger.currentData()
        e.mcu_port = self.mcu_port.currentText().strip()
        e.stitch_each, e.delete_tiles = self.stitch_each.isChecked(), self.delete_tiles.isChecked()
        e.save_stamped = self.save_stamped.isChecked()
        e.stamp_elapsed, e.stamp_clock, e.stamp_name = self.st_elapsed.isChecked(), self.st_clock.isChecked(), \
            self.st_name.isChecked()
        e.stamp_position, e.stamp_size_pct = self.st_pos.currentText(), self.st_size.value()
        e.make_videos, e.video_per_well, e.video_plate = self.make_videos.isChecked(), self.v_well.isChecked(), \
            self.v_plate.isChecked()
        e.video_fps, e.video_well_px, e.video_plate_px = self.v_fps.value(), self.v_well_px.value(), \
            self.v_plate_px.value()
        e.video_format = self.v_fmt.currentText()
        fz = project.focus
        fz.af_timepoint, fz.af_well = self.af_tp.isChecked(), self.af_well.text().strip().upper()
        fz.af_timepoint_range_um = self.af_tp_range.value()
        if self.table.rowCount():
            self._names = self.table.names()
        e.well_names = dict(self._names)

    def _edited(self, *_):
        if not self._loading:
            self.changed.emit()

    def _sync_table(self, project):
        plate = project.plate
        shape = (plate.rows, plate.cols, tuple(sorted(selected_wells(plate, project.scan))))
        if shape == self._plate_shape:
            return
        if self.table.rowCount():
            self._names = self.table.names()
        self._plate_shape = shape
        self.table.set_plate(plate.rows, plate.cols, self._names, set(shape[2]))

    def refresh(self, project, points, frames):
        """Called by the main window after every re-plan."""
        self._sync_table(project)
        e = project.experiment
        self.delete_tiles.setEnabled(self.stitch_each.isChecked())
        self.save_stamped.setEnabled(self.stitch_each.isChecked())
        self.make_videos.setEnabled(self.stitch_each.isChecked())
        self.mcu_port.setEnabled(e.trigger == "mcu_serial")
        self.trig_info.setText({
            "mcu_serial": "Program the XY sequence first (Program tab ①). At every time point the PC arms the "
                          "stored sequence and sends 'S' to the MCU over USB. Close the Arduino serial monitor.",
            "manual": "At every time point the PC arms the sequence; press START on the MCU when asked. "
                      "Only useful for a few time points.",
            "simulate": "No MCU: the PC moves the stage to every position and fires software triggers. "
                        "Slower - for tests.",
        }[e.trigger])
        n_tp = e.n_timepoints()
        try:
            scan_s = estimate_run_s(project, points, frames) if points else 0.0
        except Exception:
            scan_s = 0.0
        w, h = project.optics.image_size_px()
        bpp = 2 if "12" in project.camera.pixel_format or "10" in project.camera.pixel_format else 1
        raw_gb = len(frames) * w * h * bpp / 1e9
        wells = len(selected_wells(project.plate, project.scan))
        txt = (f"<b>{n_tp}</b> time points × {len(frames)} images ({wells} wells) · "
               f"scan ≈ {scan_s / 60:.1f} min · total ≈ {project.experiment.duration_h:.1f} h")
        txt += f"<br>Raw tiles ≈ {raw_gb:.1f} GB per time point, {raw_gb * n_tp:.0f} GB in total"
        if e.stitch_each and e.delete_tiles:
            txt += " (deleted after stitching)"
        if scan_s > e.interval_min * 60:
            txt += (f"<br><span style='color:#c62828'>The scan ({scan_s / 60:.1f} min) is longer than the "
                    f"interval: time points will start late.</span>")
        self.plan_info.setText(txt)

    # ------------------------------------------------------------------ names CSV
    def import_csv(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import well names", "", "CSV (*.csv *.txt)")
        if not path:
            return
        names, rows = {}, list(csv.reader(open(path, newline="", encoding="utf-8-sig")))
        try:
            grid = bool(rows) and len(rows[0]) > 2 and rows[0][1].strip() == "1"
            if not grid:                             # list: well,name (header row optional)
                for r in rows:
                    if len(r) >= 2 and _is_well(r[0]):
                        names[r[0].strip().upper()] = r[1].strip()
            else:                                    # grid with header row 1..N and first column A..P
                for r_i, r in enumerate(rows[1:]):
                    for c_i, val in enumerate(r[1:]):
                        if val.strip():
                            names[well_name(r_i, c_i)] = val.strip()
        except Exception as e:
            QMessageBox.warning(self, "Import", f"Cannot read {path}: {e}")
            return
        self.table.set_names(names)
        log.info("Imported %d well names from %s", len(names), path)

    def export_csv(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export well names", "well_names.csv", "CSV (*.csv)")
        if not path:
            return
        names = self.table.names()
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["well", "name"])
            for r in range(self.table.rowCount()):
                for c in range(self.table.columnCount()):
                    wn = well_name(r, c)
                    w.writerow([wn, names.get(wn, wn)])

    def refresh_ports(self):
        cur = self.mcu_port.currentText()
        self.mcu_port.blockSignals(True)
        self.mcu_port.clear()
        self.mcu_port.addItems(list_serial_ports())
        self.mcu_port.setCurrentText(cur)
        self.mcu_port.blockSignals(False)

    # ------------------------------------------------------------------ run
    def start(self):
        main = self.main
        main.sync_from_ui()
        p = main.project
        e = p.experiment
        pts = list(main.points)
        if not pts:
            QMessageBox.warning(self, "Time-lapse", "No scan positions - select wells on the Plate tab")
            return
        if out_of_range(pts, p.calib):
            QMessageBox.warning(self, "Time-lapse", "Some positions are outside the stage travel limits")
            return
        if not main.camera.is_open:
            QMessageBox.warning(self, "Time-lapse", "Open the camera first (Camera tab)")
            return
        if not main.stage.connected:
            QMessageBox.warning(self, "Time-lapse", "Connect the stage first (Stage tab)")
            return
        if p.wheel.mode == "per_pass" and not main.wheel.connected:
            QMessageBox.warning(self, "Time-lapse", "Connect the filter wheel first (Filters tab)")
            return
        if p.focus.enabled and p.focus.move_before_scan and not main.focus.connected:
            QMessageBox.warning(self, "Time-lapse", "Connect the Z stage first (Stage tab), or untick "
                                                    "'Use Z stage' there")
            return
        if p.focus.af_timepoint and not (p.focus.enabled and main.focus.connected):
            QMessageBox.warning(self, "Time-lapse", "Drift autofocus needs the Z stage: connect it on the Stage tab "
                                                    "or untick 'Autofocus before every time point'")
            return
        if e.trigger == "simulate" and p.wheel.mode == "per_position":
            QMessageBox.warning(self, "Time-lapse", "Simulation is not possible with the filter wheel on the "
                                                    "stage controller")
            return
        if main.camera_tab.run is not None and main.camera_tab.run.active:
            QMessageBox.warning(self, "Time-lapse", "An acquisition is running on the Camera tab")
            return
        name = e.name or dt.datetime.now().strftime("timelapse_%Y%m%d_%H%M%S")
        exp_dir = Path(p.camera.output_dir or Path.home() / "WellScan") / name
        if (exp_dir / EXPERIMENT_FILE).exists():
            QMessageBox.warning(self, "Time-lapse", f"{exp_dir} already contains an experiment - "
                                                    "choose another experiment name")
            return
        if e.trigger != "simulate" and QMessageBox.question(
                self, "Time-lapse",
                f"{e.n_timepoints()} time points every {e.interval_min:g} min for {e.duration_h:g} h\n→ {exp_dir}"
                "\n\nHas the XY sequence been programmed into the controller (Program tab ①) with the current "
                "scan settings?") != QMessageBox.Yes:
            return
        mcu = None
        if e.trigger == "mcu_serial":
            try:
                QApplication.setOverrideCursor(Qt.WaitCursor)
                self.mcu.connect(e.mcu_port, e.mcu_baud)
                mcu = self.mcu
            except Exception as ex:
                QMessageBox.critical(self, "Time-lapse", f"Cannot open the MCU port {e.mcu_port!r}: {ex}")
                return
            finally:
                QApplication.restoreOverrideCursor()
        main.camera_tab.b_live.setChecked(False)
        main.stage.cfg = p.zaber
        b = self.bridge
        self.run = TimeLapseRun(main.stage, main.wheel, main.camera, p, pts, exp_dir, mcu=mcu,
                                on_status=b.status.emit, on_progress=b.progress.emit,
                                on_frame=self._frame, on_done=b.done.emit, focus=main.focus)
        self._last_frame = 0.0
        self._t_start = dt.datetime.now()
        try:
            self.run.start()
        except Exception as ex:
            QMessageBox.critical(self, "Time-lapse", str(ex))
            self.run = None
            self.mcu.close()
            return
        self.prog.setMaximum(e.n_timepoints())
        self.prog.setValue(0)
        self.b_start.setEnabled(False)
        self.b_stop.setEnabled(True)
        main.camera_tab.b_start.setEnabled(False)
        main.last_run_dir = str(exp_dir)
        self._tick.start()

    def _frame(self, img, n, point):
        now = time.time()
        if now - self._last_frame > 0.5:
            self._last_frame = now
            label = self.main.project.experiment.label(point.well) if point.well else "area"
            self.bridge.frame.emit(img, f"{label} r{point.tile_row} c{point.tile_col}")

    def stop(self):
        if self.run is None or not self.run.active:
            return
        if QMessageBox.question(self, "Time-lapse", "Stop the experiment? The current scan is aborted; "
                                                    "stitched time points and videos are kept.") != QMessageBox.Yes:
            return
        self.b_stop.setEnabled(False)
        self.run.cancel()

    def _status(self, s):
        if s:
            self.state.setText(s)

    def _progress(self, k, n):
        self.prog.setMaximum(n)
        self.prog.setValue(k)

    def _update_eta(self):
        if self.run is None:
            return
        e = self.main.project.experiment
        end = self._t_start + dt.timedelta(minutes=e.start_delay_min, hours=e.duration_h)
        self.setToolTip(f"Planned end: {end:%Y-%m-%d %H:%M}")

    def _done(self, msg):
        self._tick.stop()
        self.mcu.close()
        self.b_start.setEnabled(True)
        self.b_stop.setEnabled(False)
        self.main.camera_tab.b_start.setEnabled(True)
        self.state.setText(msg)

    def shutdown(self):
        if self.run is not None and self.run.active:
            self.run.cancel()
            self.run._thread.join(30)
        self.mcu.close()

    # ------------------------------------------------------------------ videos afterwards
    def videos_from_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Experiment folder (contains experiment.json)",
                                             self.main.last_run_dir or "")
        if not d:
            return
        if not (Path(d) / EXPERIMENT_FILE).exists():
            QMessageBox.warning(self, "Videos", f"No {EXPERIMENT_FILE} in {d}")
            return
        self.main.sync_from_ui()
        exp = self.main.project.experiment     # current names / stamp / video options
        self.state.setText("Making videos …")
        run_async(make_videos, d, exp,
                  on_done=lambda files: self.state.setText(f"{len(files)} videos written to {Path(d) / 'videos'}"),
                  on_error=lambda err: QMessageBox.critical(self, "Videos", str(err)))


def _is_well(s: str) -> bool:
    try:
        parse_well_name(s)
        return True
    except (ValueError, IndexError):
        return False
