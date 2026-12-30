"""Autofocus + focus map controls (shown on the Stage tab)."""
from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QVBoxLayout, QWidget)

from ..core.autofocus import METRICS, FocusMap, default_map_wells
from ..hw.autofocus_run import autofocus_here, measure_focus_map
from .widgets import dspin, run_async

log = logging.getLogger("wellscan")


class _Bridge(QObject):
    point = Signal(float, float)
    status = Signal(str)


class FocusCurve(QWidget):
    """Sharpness vs Z of the last autofocus."""

    def __init__(self):
        super().__init__()
        self.pts = []
        self.best = None
        self.setMinimumHeight(110)

    def clear(self):
        self.pts, self.best = [], None
        self.update()

    def add(self, z, v):
        self.pts.append((z, v))
        self.update()

    def paintEvent(self, ev):
        qp = QPainter(self)
        qp.setRenderHint(QPainter.Antialiasing)
        qp.fillRect(self.rect(), QColor("#20232a"))
        qp.setPen(QColor("#9aa4b2"))
        if len(self.pts) < 2:
            qp.drawText(self.rect(), Qt.AlignCenter, "sharpness vs Z (run an autofocus)")
            return
        zs = [p[0] for p in self.pts]
        vs = [p[1] for p in self.pts]
        z0, z1 = min(zs), max(zs)
        v0, v1 = min(vs), max(vs)
        w, h, m = self.width(), self.height(), 14
        X = lambda z: m + (z - z0) / max(z1 - z0, 1e-9) * (w - 2 * m)
        Y = lambda v: h - m - (v - v0) / max(v1 - v0, 1e-12) * (h - 2 * m)
        qp.setPen(QPen(QColor("#ffb300"), 0))
        qp.setBrush(QColor("#ffb300"))
        for z, v in self.pts:
            qp.drawEllipse(QPointF(X(z), Y(v)), 2.2, 2.2)
        srt = sorted(self.pts)
        qp.setPen(QPen(QColor(255, 179, 0, 120), 1))
        qp.setBrush(Qt.NoBrush)
        qp.drawPolyline(QPolygonF([QPointF(X(z), Y(v)) for z, v in srt]))
        if self.best is not None:
            qp.setPen(QPen(QColor("#00e676"), 1.5))
            qp.drawLine(QPointF(X(self.best), m), QPointF(X(self.best), h - m))
        qp.setPen(QColor("#9aa4b2"))
        qp.drawText(4, h - 2, f"{z0:.4f}")
        qp.drawText(w - 60, h - 2, f"{z1:.4f} mm")


class FocusPanel(QGroupBox):
    changed = Signal()

    def __init__(self, main):
        super().__init__("Autofocus && focus map (Z stage + camera)")
        self.main = main
        self._cancel = threading.Event()
        self._busy = False
        self.bridge = _Bridge()
        v = QVBoxLayout(self)
        top = QHBoxLayout()
        f = QFormLayout()
        self.range = dspin(5, 5000, 100, 0, 10, " µm")
        self.coarse = dspin(0.5, 500, 10, 1, 1, " µm")
        self.fine = dspin(0.1, 100, 2, 1, 0.5, " µm")
        self.metric_box = QComboBox(); self.metric_box.addItems(METRICS)
        self.metric_box.setToolTip("laplacian: good default · tenengrad: edges/cells · brenner: fast · "
                               "normvar: phase-contrast / low-texture samples")
        self.roi = dspin(5, 100, 50, 0, 5, " % centre")
        self.backlash = dspin(0, 500, 20, 0, 5, " µm")
        f.addRow("Search ±", self.range)
        f.addRow("Coarse / fine step", _pair(self.coarse, self.fine))
        f.addRow("Sharpness metric", self.metric_box)
        f.addRow("Scored area", self.roi)
        f.addRow("Backlash approach", self.backlash)
        top.addLayout(f, 1)
        self.curve = FocusCurve()
        top.addWidget(self.curve, 1)
        v.addLayout(top)
        row = QHBoxLayout()
        self.b_af = QPushButton("Autofocus here")
        self.b_af.setStyleSheet("font-weight:bold")
        self.b_af.setToolTip("Sweeps Z around the current Z at the current XY and moves to the sharpest "
                             "image. Then press 'Set focus = current Z' (or tick 'set as focus').")
        self.b_af.clicked.connect(self.autofocus)
        self.set_focus = QCheckBox("set as focus position")
        self.set_focus.setChecked(True)
        self.b_cancel = QPushButton("Cancel")
        self.b_cancel.clicked.connect(self._cancel.set)
        row.addWidget(self.b_af); row.addWidget(self.set_focus); row.addWidget(self.b_cancel); row.addStretch(1)
        v.addLayout(row)
        self.af_info = QLabel("Focus roughly by hand first, put a well with cells / structure under the camera "
                              "and set an exposure that is not saturated.")
        self.af_info.setWordWrap(True)
        v.addWidget(self.af_info)
        mrow = QHBoxLayout()
        self.map_wells = QLineEdit()
        self.map_wells.setPlaceholderText("default: 4 corners + centre")
        self.b_map = QPushButton("Measure focus map")
        self.b_map.setToolTip("Moves to every listed well, autofocuses there and fits a plane: shows how much the "
                              "focus changes over the plate (tilt / plate-bottom sag).")
        self.b_map.clicked.connect(self.measure_map)
        mrow.addWidget(QLabel("Map wells")); mrow.addWidget(self.map_wells, 1); mrow.addWidget(self.b_map)
        v.addLayout(mrow)
        self.use_map = QCheckBox("Use the focus map")
        self.use_map.setToolTip("PC-paced runs (Simulate / software trigger): Z is moved for every well.\n"
                                "MCU runs: Z is the map's value at the centre of the scanned wells (the MCU "
                                "sequence cannot move Z per well).")
        v.addWidget(self.use_map)
        self.map_info = QLabel("No focus map")
        self.map_info.setWordWrap(True)
        v.addWidget(self.map_info)
        for w in (self.range, self.coarse, self.fine, self.roi, self.backlash):
            w.valueChanged.connect(self._edited)
        self.metric_box.currentIndexChanged.connect(self._edited)
        self.use_map.toggled.connect(self._edited)
        self.map_wells.editingFinished.connect(self._edited)
        self.bridge.point.connect(self.curve.add)
        self.bridge.status.connect(self.af_info.setText)
        self._loading = False

    # ------------------------------------------------------------------ model
    def load(self, project):
        self._loading = True
        f = project.focus
        self.range.setValue(f.af_range_um); self.coarse.setValue(f.af_coarse_um); self.fine.setValue(f.af_fine_um)
        self.metric_box.setCurrentText(f.af_metric if f.af_metric in METRICS else "laplacian")
        self.roi.setValue(f.af_roi_pct); self.backlash.setValue(f.af_backlash_um)
        self.map_wells.setText(f.map_wells); self.use_map.setChecked(f.use_map)
        self._loading = False
        self._show_map(project)

    def store(self, project):
        f = project.focus
        f.af_range_um, f.af_coarse_um, f.af_fine_um = self.range.value(), self.coarse.value(), self.fine.value()
        f.af_metric, f.af_roi_pct, f.af_backlash_um = self.metric_box.currentText(), self.roi.value(), self.backlash.value()
        f.map_wells, f.use_map = self.map_wells.text().strip(), self.use_map.isChecked()

    def _edited(self, *_):
        if not self._loading:
            self.changed.emit()

    def _show_map(self, project):
        fm = FocusMap.from_list(project.focus.focus_map)
        if not fm.points:
            self.map_info.setText(f"No focus map. Default wells: {', '.join(default_map_wells(project.plate))}")
            return
        span = fm.span_um(project.plate)
        pts = ", ".join(f"{p.well} {p.z:.4f}" for p in fm.points)
        txt = (f"{len(fm.points)} wells ({pts} mm) · focus changes <b>{span:.1f} µm</b> across the plate"
               + (f" · plane fit error {fm.residual_um():.1f} µm" if len(fm.points) > 3 else ""))
        txt += ("<br>Compare with the depth of field of your objective (≈ 25 µm at 5× NA 0.15, ≈ 8 µm at 10× "
                "NA 0.3, ≈ 2 µm at 20× NA 0.45): if the span is larger, part of the plate will be out of focus with "
                "one Z - use the map with a PC-paced run, or level the plate holder.")
        self.map_info.setText(txt)

    # ------------------------------------------------------------------ actions
    def _ready(self, need_xy=False) -> bool:
        m = self.main
        if self._busy:
            return False
        if not m.focus.connected:
            QMessageBox.warning(self, "Autofocus", "Connect the Z stage first")
            return False
        if not m.camera.is_open:
            QMessageBox.warning(self, "Autofocus", "Open the camera first (Camera tab)")
            return False
        if need_xy and not m.stage.connected:
            QMessageBox.warning(self, "Autofocus", "Connect the XY stage first")
            return False
        m.camera_tab.b_live.setChecked(False)          # autofocus grabs its own frames
        m.sync_from_ui()
        return True

    def _set_busy(self, on):
        self._busy = on
        self.b_af.setEnabled(not on)
        self.b_map.setEnabled(not on)

    def autofocus(self):
        if not self._ready():
            return
        self._cancel.clear()
        self.curve.clear()
        self._set_busy(True)
        self.af_info.setText("Autofocus running …")
        b = self.bridge
        run_async(autofocus_here, self.main.focus, self.main.camera, self.main.project,
                  cancel=self._cancel, progress=lambda z, s: b.point.emit(z, s),
                  on_done=self._af_done, on_error=self._af_error)

    def _af_done(self, res):
        self._set_busy(False)
        self.curve.best = res.z if res.ok else None
        self.curve.update()
        self.af_info.setText(("✔ " if res.ok else "✘ ") + res.message)
        if res.ok and self.set_focus.isChecked():
            self.main.stage_tab.z_focus.setValue(res.z)

    def _af_error(self, msg):
        self._set_busy(False)
        self.af_info.setText("Autofocus stopped: " + ("cancelled" if "Cancelled" in msg else msg))

    def measure_map(self):
        if not self._ready(need_xy=True):
            return
        self._cancel.clear()
        self._set_busy(True)
        b = self.bridge
        run_async(measure_focus_map, self.main.stage, self.main.focus, self.main.camera, self.main.project,
                  cancel=self._cancel, status=b.status.emit, on_done=self._map_done, on_error=self._af_error)

    def _map_done(self, fm):
        self._set_busy(False)
        p = self.main.project
        if not fm.points:
            self.af_info.setText("Focus map failed: no well could be focused")
            return
        p.focus.focus_map = fm.to_list()
        self.af_info.setText(f"Focus map measured at {len(fm.points)} wells")
        self._show_map(p)
        self.changed.emit()


def _pair(a, b):
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.addWidget(a)
    l.addWidget(b)
    return w
