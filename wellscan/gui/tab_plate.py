"""Tab 1: plate definition, camera optics (FOV) and scan pattern."""
from __future__ import annotations

import copy

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QHeaderView,
                               QMessageBox, QTableWidget, QTableWidgetItem, QLineEdit, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QPushButton, QScrollArea, QSplitter, QVBoxLayout, QWidget)

from ..core.estimate import compare_scan_orders
from ..core.plate import PRESETS, PlateDef
from .widgets import PlatePreview, dspin, ispin

CAMERA_SIDES = [("Above the plate (looking down)", "top"),
                ("Below the plate (inverted, looking up through the bottom)", "bottom")]
SIDE_HELP = {
    "top": "Camera above the plate: the image is used as it is. If the stitched wells come out "
           "rotated or mirrored, correct it with Image rotation / Mirror below.",
    "bottom": "Camera below the plate: it sees the plate mirrored left-right; WellScan mirrors it "
              "back so A1 is top-left. Rotation / Mirror below only correct how the camera is mounted.",
}

SCALE_MODES = [("Optical magnification", "magnification"),
               ("Lens: focal length + object distance", "lens"),
               ("Measured µm / pixel", "measured")]
ORDERS = [("Rows, serpentine: A1→A12, B12→B1, …", "rows_serpentine"),
          ("Rows, Z: A1→A12, B1→B12, …", "rows"),
          ("Columns, serpentine: A1→H1, H2→A2, …", "cols_serpentine"),
          ("Columns, N: A1→H1, A2→H2, …", "cols"),
          ("Blocks of wells", "blocks"), ("Custom list", "custom")]
LINE_ORDERS = ORDERS[:4]
MODES = [("Tile grid per well", "per_well"), ("Area grid over selected wells", "area")]


class PlateTab(QWidget):
    changed = Signal()          # any setting changed -> main window re-plans

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._loading = False

        form_w = QWidget()
        col = QVBoxLayout(form_w)

        # ---------------- plate
        g = QGroupBox("Well plate")
        f = QFormLayout(g)
        self.preset = QComboBox()
        self.preset.addItems(list(PRESETS) + ["Custom"])
        self.rows = ispin(1, 64, 8)
        self.cols = ispin(1, 96, 12)
        self.pitch_x = dspin(0.1, 50, 9.0, 3, 0.01, "mm")
        self.pitch_y = dspin(0.1, 50, 9.0, 3, 0.01, "mm")
        self.a1_x = dspin(0, 60, 14.38, 3, 0.01, "mm")
        self.a1_y = dspin(0, 60, 11.24, 3, 0.01, "mm")
        self.shape = QComboBox()
        self.shape.addItems(["round", "square"])
        self.well_size = dspin(0.1, 40, 6.4, 3, 0.05, "mm")
        self.length = dspin(10, 200, 127.76, 2, 0.1, "mm")
        self.width = dspin(10, 200, 85.48, 2, 0.1, "mm")
        f.addRow("Preset", self.preset)
        f.addRow("Rows / columns", _pair(self.rows, self.cols))
        f.addRow("Pitch x / y", _pair(self.pitch_x, self.pitch_y))
        f.addRow("A1 offset x / y", _pair(self.a1_x, self.a1_y))
        f.addRow("Well shape", self.shape)
        f.addRow("Well size (Ø or side)", self.well_size)
        f.addRow("Plate length / width", _pair(self.length, self.width))
        col.addWidget(g)

        # ---------------- optics
        g = QGroupBox("Camera && optics")
        f = QFormLayout(g)
        self.px_x = ispin(16, 20000, 4512, "px")
        self.px_y = ispin(16, 20000, 4512, "px")
        self.pixel_um = dspin(0.5, 30, 2.74, 3, 0.01, "µm")
        self.binning = QComboBox()
        self.binning.addItems(["1", "2", "3", "4"])
        self.roi_w = ispin(0, 20000, 0, "px")
        self.roi_h = ispin(0, 20000, 0, "px")
        self.roi_w.setSpecialValueText("full")
        self.roi_h.setSpecialValueText("full")
        self.scale_mode = QComboBox()
        for t, _ in SCALE_MODES:
            self.scale_mode.addItem(t)
        self.mag = dspin(0.01, 200, 1.0, 4, 0.1, "x")
        self.focal = dspin(1, 2000, 50, 2, 1, "mm")
        self.obj_dist = dspin(1, 5000, 150, 2, 1, "mm")
        self.meas = dspin(0.01, 500, 2.74, 4, 0.01, "µm/px")
        self.side = QComboBox()
        for t, _ in CAMERA_SIDES:
            self.side.addItem(t)
        self.side.setToolTip("Where the camera looks from. Results are always shown as seen from above\n"
                             "(A1 top-left); a camera below the plate sees it mirrored, which is undone.")
        self.side_info = QLabel()
        self.side_info.setWordWrap(True)
        self.side_info.setStyleSheet("color:#555")
        self.rot = QComboBox()
        self.rot.addItems(["0°", "90° CCW", "180°", "270° CCW"])
        self.mirror = QCheckBox("Mirror horizontally")
        self.fine = dspin(-10, 10, 0.0, 3, 0.05, "°")
        self.optics_info = QLabel()
        self.optics_info.setStyleSheet("color:#1565c0")
        f.addRow("Sensor pixels x / y", _pair(self.px_x, self.px_y))
        f.addRow("Pixel size", self.pixel_um)
        f.addRow("Binning", self.binning)
        f.addRow("ROI width / height", _pair(self.roi_w, self.roi_h))
        f.addRow("Scale from", self.scale_mode)
        f.addRow("Magnification", self.mag)
        f.addRow("Focal length", self.focal)
        f.addRow("Object (focus) distance", self.obj_dist)
        f.addRow("Measured scale", self.meas)
        f.addRow("Camera position", self.side)
        f.addRow("", self.side_info)
        f.addRow("Image rotation", self.rot)
        f.addRow("", self.mirror)
        f.addRow("Fine rotation", self.fine)
        f.addRow(self.optics_info)
        self._opt_form = f
        col.addWidget(g)

        # ---------------- scan
        g = QGroupBox("Scan pattern")
        f = QFormLayout(g)
        self.mode = QComboBox()
        for t, _ in MODES:
            self.mode.addItem(t)
        self.overlap = dspin(0, 90, 15, 1, 1, "%")
        self.margin = dspin(0, 10, 0.2, 2, 0.05, "mm")
        self.order = QComboBox()
        for t, _ in ORDERS:
            self.order.addItem(t)
        self.blk_w = ispin(1, 48, 4, " cols")
        self.blk_h = ispin(1, 32, 2, " rows")
        self.blk_order = QComboBox()
        self.in_blk = QComboBox()
        for t, _ in LINE_ORDERS:
            self.blk_order.addItem(t)
            self.in_blk.addItem(t)
        self.custom = QLineEdit()
        self.custom.setPlaceholderText("e.g. A1-A4, B1-B4, A5-A8, B5-B8")
        self.custom.setToolTip("Wells in visiting order, separated by commas.\n"
                               "A1-A4 runs along a row, A1-H1 down a column, A4-A1 backwards;\n"
                               "C3-D6 is a rectangle (row by row).\n"
                               "Selected wells that are not listed are scanned afterwards, row by row.")
        self.tile_order = QComboBox()
        for t, _ in LINE_ORDERS:
            self.tile_order.addItem(t)
        self.skip = QCheckBox("Skip tiles that miss the well")
        bl = QHBoxLayout()
        for text, fn in (("All", lambda: self.preview.set_all(True)),
                         ("None", lambda: self.preview.set_all(False)),
                         ("Invert", lambda: self.preview.invert())):
            b = QPushButton(text)
            b.clicked.connect(fn)
            bl.addWidget(b)
        f.addRow("Mode", self.mode)
        f.addRow("Min. overlap", self.overlap)
        f.addRow("Margin around well", self.margin)
        f.addRow("Well order", self.order)
        self._blk_pair = _pair(self.blk_w, self.blk_h)
        f.addRow("Block size", self._blk_pair)
        f.addRow("Block order", self.blk_order)
        f.addRow("Order inside block", self.in_blk)
        f.addRow("Custom order", self.custom)
        f.addRow("Tile order in well", self.tile_order)
        b_cmp = QPushButton("Compare scan times of all patterns…")
        b_cmp.setToolTip("Estimated run time of every well order × tile order with the current plate, wells,\n"
                         "optics, stage speed/acceleration, settle time and exposure.")
        b_cmp.clicked.connect(self.compare_orders)
        f.addRow(b_cmp)
        self._scan_form = f
        f.addRow("", self.skip)
        f.addRow("Select wells", bl)
        col.addWidget(g)
        col.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidget(form_w)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(400)

        right = QWidget()
        rl = QVBoxLayout(right)
        self.preview = PlatePreview()
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        hint = QLabel("Click a well to toggle it, drag a box to toggle a block. Yellow = camera tiles, "
                      "red = scan path (green dot = start), cyan = current camera position.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:gray")
        rl.addWidget(self.preview, 1)
        rl.addWidget(self.summary)
        rl.addWidget(hint)

        sp = QSplitter()
        sp.addWidget(scroll)
        sp.addWidget(right)
        sp.setStretchFactor(1, 1)
        lay = QHBoxLayout(self)
        lay.addWidget(sp)

        # signals
        self.preset.currentTextChanged.connect(self._preset_changed)
        # (connected before _edited so the plate name is already "Custom" when the change is stored)
        for w in (self.rows, self.cols, self.pitch_x, self.pitch_y, self.a1_x, self.a1_y, self.well_size,
                  self.length, self.width, self.shape):
            sig = w.currentIndexChanged if isinstance(w, QComboBox) else w.valueChanged
            sig.connect(self._mark_custom)
        for w in (self.rows, self.cols, self.px_x, self.px_y, self.roi_w, self.roi_h):
            w.valueChanged.connect(self._edited)
        for w in (self.pitch_x, self.pitch_y, self.a1_x, self.a1_y, self.well_size, self.length, self.width,
                  self.pixel_um, self.mag, self.focal, self.obj_dist, self.meas, self.fine, self.overlap,
                  self.margin, self.blk_w, self.blk_h):
            w.valueChanged.connect(self._edited)
        self.custom.editingFinished.connect(self._edited)
        for w in (self.shape, self.binning, self.scale_mode, self.side, self.rot, self.mode, self.order,
                  self.blk_order, self.in_blk, self.tile_order):
            w.currentIndexChanged.connect(self._edited)
        for w in (self.mirror, self.skip):
            w.toggled.connect(self._edited)
        self.preview.selectionChanged.connect(self._selection)

    # ------------------------------------------------------------------ model <-> UI
    def load(self, project):
        self._loading = True
        try:
            p, o, s = project.plate, project.optics, project.scan
            self.preset.setCurrentText(p.name if p.name in PRESETS else "Custom")
            self.rows.setValue(p.rows); self.cols.setValue(p.cols)
            self.pitch_x.setValue(p.pitch_x); self.pitch_y.setValue(p.pitch_y)
            self.a1_x.setValue(p.a1_x); self.a1_y.setValue(p.a1_y)
            self.shape.setCurrentText(p.well_shape); self.well_size.setValue(p.well_size)
            self.length.setValue(p.length); self.width.setValue(p.width)
            self.px_x.setValue(o.sensor_px_x); self.px_y.setValue(o.sensor_px_y)
            self.pixel_um.setValue(o.pixel_um); self.binning.setCurrentText(str(o.binning))
            self.roi_w.setValue(o.roi_w); self.roi_h.setValue(o.roi_h)
            self.scale_mode.setCurrentIndex([m for _, m in SCALE_MODES].index(o.scale_mode))
            self.mag.setValue(o.magnification); self.focal.setValue(o.focal_length_mm)
            self.obj_dist.setValue(o.object_distance_mm); self.meas.setValue(o.measured_um_per_px)
            sides = [m for _, m in CAMERA_SIDES]
            self.side.setCurrentIndex(sides.index(o.camera_side) if o.camera_side in sides else 0)
            self.rot.setCurrentIndex(o.rot90 % 4); self.mirror.setChecked(o.mirror)
            self.fine.setValue(o.fine_angle_deg)
            self.mode.setCurrentIndex([m for _, m in MODES].index(s.mode))
            self.overlap.setValue(s.overlap_pct); self.margin.setValue(s.margin_mm)
            orders = [m for _, m in ORDERS]
            self.order.setCurrentIndex(orders.index(s.well_order) if s.well_order in orders else 0)
            lines = [m for _, m in LINE_ORDERS]
            self.blk_w.setValue(s.block_cols); self.blk_h.setValue(s.block_rows)
            self.blk_order.setCurrentIndex(lines.index(s.block_order) if s.block_order in lines else 1)
            self.in_blk.setCurrentIndex(lines.index(s.in_block_order) if s.in_block_order in lines else 1)
            self.tile_order.setCurrentIndex(lines.index(s.tile_order) if s.tile_order in lines else 0)
            self.custom.setText(s.custom_order)
            self.skip.setChecked(s.skip_outside_tiles)
        finally:
            self._loading = False
        self._update_visibility()

    def store(self, project):
        p = project.plate
        p.name = self.preset.currentText()
        p.rows, p.cols = self.rows.value(), self.cols.value()
        p.pitch_x, p.pitch_y = self.pitch_x.value(), self.pitch_y.value()
        p.a1_x, p.a1_y = self.a1_x.value(), self.a1_y.value()
        p.well_shape, p.well_size = self.shape.currentText(), self.well_size.value()
        p.length, p.width = self.length.value(), self.width.value()
        o = project.optics
        o.sensor_px_x, o.sensor_px_y = self.px_x.value(), self.px_y.value()
        o.pixel_um, o.binning = self.pixel_um.value(), int(self.binning.currentText())
        o.roi_w, o.roi_h = self.roi_w.value(), self.roi_h.value()
        o.scale_mode = SCALE_MODES[self.scale_mode.currentIndex()][1]
        o.magnification, o.focal_length_mm = self.mag.value(), self.focal.value()
        o.object_distance_mm, o.measured_um_per_px = self.obj_dist.value(), self.meas.value()
        o.camera_side = CAMERA_SIDES[self.side.currentIndex()][1]
        o.rot90, o.mirror, o.fine_angle_deg = self.rot.currentIndex(), self.mirror.isChecked(), self.fine.value()
        s = project.scan
        s.mode = MODES[self.mode.currentIndex()][1]
        s.overlap_pct, s.margin_mm = self.overlap.value(), self.margin.value()
        s.well_order = ORDERS[self.order.currentIndex()][1]
        s.block_cols, s.block_rows = self.blk_w.value(), self.blk_h.value()
        s.block_order = LINE_ORDERS[self.blk_order.currentIndex()][1]
        s.in_block_order = LINE_ORDERS[self.in_blk.currentIndex()][1]
        s.tile_order = LINE_ORDERS[self.tile_order.currentIndex()][1]
        s.custom_order = self.custom.text().strip()
        s.skip_outside_tiles = self.skip.isChecked()

    def compare_orders(self):
        self.main.sync_from_ui()
        p = self.main.project
        try:
            rows = compare_scan_orders(p)
        except ValueError as e:
            QMessageBox.warning(self, "Scan time", str(e))
            return
        if not rows:
            QMessageBox.warning(self, "Scan time", "No scan positions - select wells first")
            return
        dlg = OrderCompareDialog(self, rows, (p.scan.well_order, p.scan.tile_order), p.scan.mode)
        if dlg.exec() != QDialog.Accepted:
            return
        wo, to = dlg.choice()
        p.scan.well_order, p.scan.tile_order = wo, to
        self.load(p)
        self.changed.emit()

    # ------------------------------------------------------------------ events
    def _preset_changed(self, name):
        if self._loading or name not in PRESETS:
            return
        self.main.project.plate = copy.deepcopy(PRESETS[name])
        self.main.project.scan.selected = []
        self.load(self.main.project)
        self.changed.emit()

    def _mark_custom(self, *_):
        if self._loading:
            return
        name = self.preset.currentText()
        if name in PRESETS:
            cur = PlateDef(name, self.rows.value(), self.cols.value(), self.pitch_x.value(), self.pitch_y.value(),
                           self.a1_x.value(), self.a1_y.value(), self.shape.currentText(), self.well_size.value(),
                           self.length.value(), self.width.value())
            if cur != PRESETS[name]:
                self._loading = True
                self.preset.setCurrentText("Custom")
                self._loading = False

    def _edited(self, *_):
        if self._loading:
            return
        self._update_visibility()
        self.changed.emit()

    def _selection(self, names):
        self.main.project.scan.selected = names
        self.changed.emit()

    def _update_visibility(self):
        mode = SCALE_MODES[self.scale_mode.currentIndex()][1]
        f = self._opt_form
        for w, show in ((self.mag, mode == "magnification"), (self.focal, mode == "lens"),
                        (self.obj_dist, mode == "lens"), (self.meas, mode == "measured")):
            f.setRowVisible(w, show)
        order = ORDERS[self.order.currentIndex()][1]
        g = self._scan_form
        for w in (self._blk_pair, self.blk_order, self.in_blk):
            g.setRowVisible(w, order == "blocks")
        g.setRowVisible(self.custom, order == "custom")
        self.side_info.setText(SIDE_HELP[CAMERA_SIDES[self.side.currentIndex()][1]])

    def refresh(self, project, points, summary: str):
        o = project.optics
        try:
            fw, fh = o.fov_mm()
            txt = (f"Magnification {o.effective_magnification():.4f}x · "
                   f"pixel at sample {o.object_pixel_um():.3f} µm\n"
                   f"Image {o.image_size_px()[0]}x{o.image_size_px()[1]} px · FOV {fw:.3f} x {fh:.3f} mm")
            if o.scale_mode == "lens":
                txt += f"\nLens-to-sensor distance {o.image_distance_mm():.2f} mm"
        except ValueError as e:
            txt = f"<span style='color:red'>{e}</span>"
        self.optics_info.setText(txt)
        self.preview.set_data(project.plate, project.optics, points, project.scan.selected)
        self.summary.setText(summary)


_SHORT = {"rows_serpentine": "Rows, serpentine", "rows": "Rows, Z", "cols_serpentine": "Columns, serpentine",
          "cols": "Columns, N", "blocks": "Blocks (current)", "custom": "Custom list"}


def _fmt_s(t: float) -> str:
    m, s = divmod(int(round(t)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class OrderCompareDialog(QDialog):
    def __init__(self, parent, rows, current, scan_mode):
        super().__init__(parent)
        self.setWindowTitle("Scan time of each pattern")
        self.resize(760, 520)
        self.rows = rows
        v = QVBoxLayout(self)
        best = rows[0]["seconds"]
        info = QLabel(
            f"Estimated with the current settings, {rows[0]['positions']} positions. <b>Moving</b> is the only part "
            "the pattern changes; <b>fixed</b> = settle + exposure + MCU handshake per image (lower them for big "
            "gains: settle time, exposure, fewer tiles via overlap or 'skip tiles').")
        info.setWordWrap(True)
        v.addWidget(info)
        t = QTableWidget(len(rows), 6)
        t.setHorizontalHeaderLabels(["Well order", "Tile order", "Total", "vs fastest", "Moving / fixed",
                                     "Path (m)"])
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for col in (0, 1, 3):
            t.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        cur_row = 0
        for i, r in enumerate(rows):
            wo = "(area grid)" if scan_mode == "area" else _SHORT[r["well_order"]]
            vals = [wo, _SHORT[r["tile_order"]], _fmt_s(r["seconds"]),
                    "fastest" if i == 0 else f"+{_fmt_s(r['seconds'] - best)} (+{(r['seconds'] / best - 1) * 100:.0f}%)",
                    f"{_fmt_s(r['move_s'])} / {_fmt_s(r['fixed_s'])}", f"{r['path_mm'] / 1000:.2f}"]
            for j, val in enumerate(vals):
                it = QTableWidgetItem(val)
                if (r["well_order"], r["tile_order"]) == current:
                    it.setBackground(QColor(255, 243, 205))
                    cur_row = i
                t.setItem(i, j, it)
        t.selectRow(0)
        self.table = t
        v.addWidget(t, 1)
        note = QLabel(f"Yellow = current setting ({_fmt_s(rows[cur_row]['seconds'])}). The model assumes both axes "
                      "move alike; time a real run (log: 'Acquisition finished … in N s') to confirm.")
        note.setWordWrap(True)
        note.setStyleSheet("color:gray")
        v.addWidget(note)
        bb = QDialogButtonBox()
        self.b_use = bb.addButton("Use selected pattern", QDialogButtonBox.AcceptRole)
        bb.addButton(QDialogButtonBox.Close)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        t.doubleClicked.connect(self.accept)
        v.addWidget(bb)

    def choice(self):
        r = self.rows[max(self.table.currentRow(), 0)]
        return r["well_order"], r["tile_order"]


def _pair(a, b):
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.addWidget(a)
    l.addWidget(b)
    return w
