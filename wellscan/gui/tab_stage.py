"""Tab 2: Zaber connection, jogging, travel limits and plate -> stage calibration."""
from __future__ import annotations

import logging

import numpy as np
from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout, QGridLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ..core.calibration import TaughtPoint
from ..core.plate import parse_well_name
from ..hw.zaber_stage import list_serial_ports
from .focus_panel import FocusPanel
from .widgets import dspin, ispin, run_async

log = logging.getLogger("wellscan")


class StageTab(QWidget):
    changed = Signal()
    positionChanged = Signal(float, float)    # stage mm

    def __init__(self, main):
        super().__init__()
        self.main = main
        self.stage = main.stage
        self._loading = False
        self._busy = False

        left = QVBoxLayout()
        # ---------------- connection
        g = QGroupBox("XY stage (Zaber controller, USB)")
        f = QFormLayout(g)
        self.port = QComboBox()
        self.port.setEditable(True)
        b_ref = QPushButton("↻")
        b_ref.setFixedWidth(32)
        b_ref.clicked.connect(self.refresh_ports)
        self.baud = QComboBox()
        self.baud.addItems(["115200", "9600"])
        self.addr = ispin(1, 99, 1)
        self.ax_x = ispin(1, 9, 1)
        self.ax_y = ispin(1, 9, 2)
        self.b_conn = QPushButton("Connect")
        self.b_conn.clicked.connect(self.toggle_connect)
        self.info = QLabel("Not connected")
        self.info.setWordWrap(True)
        row = QHBoxLayout(); row.addWidget(self.port, 1); row.addWidget(b_ref)
        f.addRow("Serial port", row)
        f.addRow("Baud", self.baud)
        f.addRow("Device address", self.addr)
        f.addRow("Axis for X / Y", _pair(self.ax_x, self.ax_y))
        f.addRow(self.b_conn)
        f.addRow(self.info)
        left.addWidget(g)

        # ---------------- motion
        g = QGroupBox("Position && jog")
        gl = QGridLayout(g)
        self.pos = QLabel("X —   Y —")
        self.pos.setStyleSheet("font: bold 14pt monospace")
        self.step = QComboBox()
        self.step.addItems(["0.005", "0.01", "0.05", "0.1", "0.5", "1", "5", "10"])
        self.step.setCurrentText("0.1")
        self.b_home = QPushButton("Home")
        self.b_stop = QPushButton("STOP")
        self.b_stop.setStyleSheet("background:#c62828;color:white;font-weight:bold")
        jog = {}
        for name, (dx, dy) in {"X-": (-1, 0), "X+": (1, 0), "Y-": (0, -1), "Y+": (0, 1)}.items():
            b = QPushButton(name)
            b.clicked.connect(lambda _=False, dx=dx, dy=dy: self.jog(dx, dy))
            jog[name] = b
        self.gx = dspin(-1000, 1000, 0, 4, 1, "mm")
        self.gy = dspin(-1000, 1000, 0, 4, 1, "mm")
        b_go = QPushButton("Go to X/Y")
        b_go.clicked.connect(lambda: self.move_to(self.gx.value(), self.gy.value()))
        self.goto_well = QLineEdit("A1")
        self.goto_well.setMaximumWidth(60)
        b_gw = QPushButton("Centre well under camera")
        b_gw.clicked.connect(self.go_to_well)
        gl.addWidget(self.pos, 0, 0, 1, 4)
        gl.addWidget(QLabel("Step (mm)"), 1, 0); gl.addWidget(self.step, 1, 1)
        gl.addWidget(self.b_home, 1, 2); gl.addWidget(self.b_stop, 1, 3)
        gl.addWidget(jog["Y-"], 2, 1); gl.addWidget(jog["X-"], 3, 0)
        gl.addWidget(jog["X+"], 3, 2); gl.addWidget(jog["Y+"], 4, 1)
        gl.addWidget(self.gx, 5, 0); gl.addWidget(self.gy, 5, 1); gl.addWidget(b_go, 5, 2, 1, 2)
        gl.addWidget(QLabel("Well"), 6, 0); gl.addWidget(self.goto_well, 6, 1); gl.addWidget(b_gw, 6, 2, 1, 2)
        self.io_lbl = QLabel("DI: —   DO: —")
        gl.addWidget(self.io_lbl, 7, 0, 1, 4)
        self.b_home.clicked.connect(self.home)
        self.b_stop.clicked.connect(self.stop)
        left.addWidget(g)

        # ---------------- limits
        g = QGroupBox("Stage travel limits (scan points are checked against these)")
        f = QFormLayout(g)
        self.xmin = dspin(-1000, 1000, 0, 3, 1, "mm"); self.xmax = dspin(-1000, 1000, 100, 3, 1, "mm")
        self.ymin = dspin(-1000, 1000, 0, 3, 1, "mm"); self.ymax = dspin(-1000, 1000, 120, 3, 1, "mm")
        b_rl = QPushButton("Read limits from controller")
        b_rl.clicked.connect(self.read_limits)
        f.addRow("X min / max", _pair(self.xmin, self.xmax))
        f.addRow("Y min / max", _pair(self.ymin, self.ymax))
        f.addRow(b_rl)
        left.addWidget(g)

        # ---------------- Z focus stage (own USB connection)
        g = QGroupBox("Z focus stage (own USB connection)")
        f = QFormLayout(g)
        self.z_en = QCheckBox("Use Z stage")
        self.z_port = QComboBox(); self.z_port.setEditable(True)
        b_zref = QPushButton("↻"); b_zref.setFixedWidth(32)
        b_zref.clicked.connect(self.refresh_ports)
        zrow = QHBoxLayout(); zrow.addWidget(self.z_port, 1); zrow.addWidget(b_zref)
        self.z_addr = ispin(1, 99, 1)
        self.z_axis = ispin(1, 9, 1)
        self.z_conn = QPushButton("Connect Z")
        self.z_conn.clicked.connect(self.toggle_z)
        self.z_info = QLabel("Not connected")
        self.z_info.setWordWrap(True)
        self.z_pos = QLabel("Z —")
        self.z_pos.setStyleSheet("font: bold 12pt monospace")
        self.z_step = QComboBox()
        self.z_step.addItems(["1", "2", "5", "10", "25", "50", "100", "500", "1000"])
        self.z_step.setCurrentText("10")
        self.z_up = QPushButton("Z+")
        self.z_dn = QPushButton("Z−")
        self.z_up.clicked.connect(lambda: self.jog_z(1))
        self.z_dn.clicked.connect(lambda: self.jog_z(-1))
        self.z_home = QPushButton("Home Z")
        self.z_home.clicked.connect(lambda: self._run_z(self.main.focus.home))
        jrow = QHBoxLayout()
        for w in (QLabel("Step (µm)"), self.z_step, self.z_dn, self.z_up, self.z_home):
            jrow.addWidget(w)
        self.z_focus = dspin(-1000, 1000, 0, 4, 0.01, "mm")
        self.z_set = QPushButton("Set focus = current Z")
        self.z_set.clicked.connect(self.set_focus_here)
        self.z_go = QPushButton("Go to focus")
        self.z_go.clicked.connect(lambda: self._run_z(self.main.focus.go_focus))
        frow = QHBoxLayout(); frow.addWidget(self.z_set); frow.addWidget(self.z_go)
        self.z_min = dspin(-1000, 1000, 0, 3, 0.1, "mm")
        self.z_max = dspin(-1000, 1000, 10, 3, 0.1, "mm")
        b_zl = QPushButton("Read")
        b_zl.setFixedWidth(50)
        b_zl.clicked.connect(self.read_z_limits)
        lrow = QHBoxLayout(); lrow.addWidget(self.z_min); lrow.addWidget(self.z_max); lrow.addWidget(b_zl)
        self.z_before = QCheckBox("Move to focus before every scan / time point")
        self.z_choff = QCheckBox("Add the channel's Z offset (Filters tab) per pass")
        self.z_settle = dspin(0, 10000, 100, 0, 10, " ms")
        f.addRow(self.z_en)
        f.addRow("Serial port", zrow)
        f.addRow("Device address / axis", _pair(self.z_addr, self.z_axis))
        f.addRow(self.z_conn)
        f.addRow(self.z_info)
        f.addRow(self.z_pos)
        f.addRow(jrow)
        f.addRow("Focus position", self.z_focus)
        f.addRow(frow)
        f.addRow("Z limits min / max", lrow)
        f.addRow("Settle after Z move", self.z_settle)
        f.addRow(self.z_before)
        f.addRow(self.z_choff)
        left.addWidget(g)
        self._z_buttons = (self.z_up, self.z_dn, self.z_home, self.z_set, self.z_go, b_zl)
        for b in self._z_buttons:
            b.setEnabled(False)
        left.addStretch(1)

        # ---------------- calibration
        right = QVBoxLayout()
        g = QGroupBox("Plate → stage calibration")
        v = QVBoxLayout(g)
        expl = QLabel(
            "Teach wells: centre a well on the camera crosshair (Camera tab, live view) and press "
            "<b>Teach</b>. 1 well = offset only, 2 wells (e.g. A1 + A12) = rotation + scale, "
            "3 wells (A1, A12, H1) = full affine. With no taught wells the manual A1 position is used.")
        expl.setWordWrap(True)
        v.addWidget(expl)
        f = QFormLayout()
        self.swap = QCheckBox("Stage X moves along plate rows (plate rotated 90°)")
        self.xsign = QComboBox(); self.xsign.addItems(["-1 (typical)", "+1"])
        self.ysign = QComboBox(); self.ysign.addItems(["-1 (typical)", "+1"])
        self.a1x = dspin(-1000, 1000, 50, 4, 0.1, "mm")
        self.a1y = dspin(-1000, 1000, 60, 4, 0.1, "mm")
        f.addRow(self.swap)
        f.addRow("Stage X per plate +x", self.xsign)
        f.addRow("Stage Y per plate +y", self.ysign)
        f.addRow("Manual A1 stage X / Y", _pair(self.a1x, self.a1y))
        v.addLayout(f)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Well", "Stage X (mm)", "Stage Y (mm)"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        v.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.teach_well = QLineEdit("A1"); self.teach_well.setMaximumWidth(60)
        b_teach = QPushButton("Teach current position")
        b_teach.clicked.connect(self.teach)
        b_rm = QPushButton("Remove selected")
        b_rm.clicked.connect(self.remove_selected)
        b_clr = QPushButton("Clear")
        b_clr.clicked.connect(self.clear_points)
        row.addWidget(QLabel("Well")); row.addWidget(self.teach_well); row.addWidget(b_teach)
        row.addWidget(b_rm); row.addWidget(b_clr)
        v.addLayout(row)
        self.cal_info = QLabel()
        self.cal_info.setStyleSheet("color:#1565c0")
        v.addWidget(self.cal_info)
        right.addWidget(g)
        self.focus_panel = FocusPanel(main)
        self.focus_panel.changed.connect(self._edited)
        right.addWidget(self.focus_panel)

        lay = QHBoxLayout(self)
        lw = QWidget(); lw.setLayout(left)
        scroll = QScrollArea(); scroll.setWidget(lw); scroll.setWidgetResizable(True)
        scroll.setMaximumWidth(490); scroll.setMinimumWidth(450)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lay.addWidget(scroll)
        lay.addLayout(right, 1)

        for w in (self.xmin, self.xmax, self.ymin, self.ymax, self.a1x, self.a1y):
            w.valueChanged.connect(self._edited)
        for w in (self.xsign, self.ysign):
            w.currentIndexChanged.connect(self._edited)
        self.swap.toggled.connect(self._edited)
        for w in (self.z_addr, self.z_axis, self.z_focus, self.z_min, self.z_max, self.z_settle):
            w.valueChanged.connect(self._edited)
        for w in (self.z_en, self.z_before, self.z_choff):
            w.toggled.connect(self._edited)
        self.z_port.currentTextChanged.connect(self._edited)
        self.table.itemChanged.connect(self._table_edited)

        self.timer = QTimer(self)
        self.timer.setInterval(300)
        self.timer.timeout.connect(self.poll)
        self.refresh_ports()
        self._set_enabled(False)

    # ------------------------------------------------------------------ model
    def load(self, project):
        self._loading = True
        try:
            z, c = project.zaber, project.calib
            if z.port:
                self.port.setCurrentText(z.port)
            self.baud.setCurrentText(str(z.baud))
            self.addr.setValue(z.device_address); self.ax_x.setValue(z.axis_x); self.ax_y.setValue(z.axis_y)
            self.xmin.setValue(c.x_min); self.xmax.setValue(c.x_max)
            self.ymin.setValue(c.y_min); self.ymax.setValue(c.y_max)
            self.swap.setChecked(c.swap_axes)
            self.xsign.setCurrentIndex(0 if c.x_sign < 0 else 1)
            self.ysign.setCurrentIndex(0 if c.y_sign < 0 else 1)
            self.a1x.setValue(c.a1_stage_x); self.a1y.setValue(c.a1_stage_y)
            self.table.setRowCount(0)
            for p in c.points:
                self._add_row(p)
            fz = project.focus
            self.z_en.setChecked(fz.enabled)
            if fz.port:
                self.z_port.setCurrentText(fz.port)
            self.z_addr.setValue(fz.device_address); self.z_axis.setValue(fz.axis)
            self.z_focus.setValue(fz.focus_mm)
            self.z_min.setValue(fz.min_mm); self.z_max.setValue(fz.max_mm)
            self.z_settle.setValue(fz.settle_ms)
            self.z_before.setChecked(fz.move_before_scan); self.z_choff.setChecked(fz.channel_offsets)
            self.focus_panel.load(project)
        finally:
            self._loading = False

    def store(self, project):
        z, c = project.zaber, project.calib
        z.port = self.port.currentText().strip()
        z.baud = int(self.baud.currentText())
        z.device_address, z.axis_x, z.axis_y = self.addr.value(), self.ax_x.value(), self.ax_y.value()
        c.x_min, c.x_max, c.y_min, c.y_max = self.xmin.value(), self.xmax.value(), self.ymin.value(), self.ymax.value()
        c.swap_axes = self.swap.isChecked()
        c.x_sign = -1 if self.xsign.currentIndex() == 0 else 1
        c.y_sign = -1 if self.ysign.currentIndex() == 0 else 1
        c.a1_stage_x, c.a1_stage_y = self.a1x.value(), self.a1y.value()
        pts = []
        for r in range(self.table.rowCount()):
            try:
                pts.append(TaughtPoint(self.table.item(r, 0).text().strip().upper(),
                                       float(self.table.item(r, 1).text()), float(self.table.item(r, 2).text())))
            except (ValueError, AttributeError):
                pass
        c.points = pts
        fz = project.focus
        fz.enabled = self.z_en.isChecked()
        fz.port = self.z_port.currentText().strip()
        fz.device_address, fz.axis = self.z_addr.value(), self.z_axis.value()
        fz.focus_mm = self.z_focus.value()
        fz.min_mm, fz.max_mm = self.z_min.value(), self.z_max.value()
        fz.settle_ms = self.z_settle.value()
        fz.move_before_scan, fz.channel_offsets = self.z_before.isChecked(), self.z_choff.isChecked()
        self.focus_panel.store(project)
        self.main.focus.cfg = fz if self.main.focus.connected else self.main.focus.cfg

    def refresh(self, project):
        self.cal_info.setText(project.calib.describe(project.plate))

    def _edited(self, *_):
        if not self._loading:
            self.changed.emit()

    def _table_edited(self, *_):
        if not self._loading:
            self.changed.emit()

    def _add_row(self, p: TaughtPoint):
        r = self.table.rowCount()
        self.table.insertRow(r)
        for i, v in enumerate((p.well, f"{p.stage_x:.4f}", f"{p.stage_y:.4f}")):
            self.table.setItem(r, i, QTableWidgetItem(v))

    # ------------------------------------------------------------------ connection
    def refresh_ports(self):
        ports = list_serial_ports()
        for combo in (self.port, getattr(self, "z_port", None)):
            if combo is None:
                continue
            cur = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(ports)
            if cur:
                combo.setCurrentText(cur)
            combo.blockSignals(False)

    # ------------------------------------------------------------------ Z
    def toggle_z(self):
        z = self.main.focus
        if z.connected:
            z.disconnect()
            self.z_conn.setText("Connect Z")
            self.z_info.setText("Disconnected")
            for b in self._z_buttons:
                b.setEnabled(False)
            return
        self.main.sync_from_ui()
        cfg = self.main.project.focus
        clash = port_clash(self.main.project, "z")
        if clash:
            QMessageBox.warning(self, "Z stage", clash)
            return
        self.z_conn.setEnabled(False)
        self.z_info.setText(f"Connecting to {cfg.port} ...")

        def ok(info):
            self.z_conn.setEnabled(True)
            self.z_conn.setText("Disconnect Z")
            self.z_info.setText(info)
            for b in self._z_buttons:
                b.setEnabled(True)
            if not self.timer.isActive():
                self.timer.start()
            try:
                if not z.is_homed():
                    log.warning("Z stage is not homed - press Home Z before moving")
            except Exception:
                pass

        def fail(msg):
            self.z_conn.setEnabled(True)
            self.z_info.setText("Connection failed")
            QMessageBox.critical(self, "Z stage", msg)
        run_async(z.connect, cfg, on_done=ok, on_error=fail)

    def _run_z(self, fn, *a):
        if not self.main.focus.connected:
            return
        self.main.sync_from_ui()
        self.main.focus.cfg = self.main.project.focus
        run_async(fn, *a, on_error=lambda m: QMessageBox.critical(self, "Z stage", m))

    def jog_z(self, sign):
        self._run_z(self.main.focus.move_rel, sign * float(self.z_step.currentText()) / 1000.0)

    def set_focus_here(self):
        try:
            z = self.main.focus.position()
        except Exception as e:
            QMessageBox.warning(self, "Z stage", str(e))
            return
        self.z_focus.setValue(z)
        log.info("Focus position set to Z %.4f mm", z)

    def read_z_limits(self):
        try:
            lo, hi = self.main.focus.travel_limits()
        except Exception as e:
            QMessageBox.warning(self, "Z stage", f"Could not read limits: {e}")
            return
        self.z_min.setValue(lo); self.z_max.setValue(hi)
        log.info("Z travel limits %.3f..%.3f mm (lower the max so the objective cannot touch the plate)", lo, hi)

    def _set_enabled(self, on: bool):
        z_widgets = set(self._z_buttons) | {self.z_conn}
        for w in self.findChildren(QPushButton):
            if w not in (self.b_conn,) and w not in z_widgets and w.text() != "↻" \
                    and not self.focus_panel.isAncestorOf(w) \
                    and w.text() not in ("Remove selected", "Clear"):
                w.setEnabled(on)

    def toggle_connect(self):
        if self.stage.connected:
            if not self.main.focus.connected:
                self.timer.stop()
            self.stage.disconnect()
            self.b_conn.setText("Connect")
            self.info.setText("Disconnected")
            self._set_enabled(False)
            self.main.set_stage_status("Stage: disconnected")
            return
        self.main.sync_from_ui()
        cfg = self.main.project.zaber
        if not cfg.port:
            QMessageBox.warning(self, "Zaber", "Select a serial port first")
            return
        clash = port_clash(self.main.project, "xy")
        if clash:
            QMessageBox.warning(self, "Zaber", clash)
            return
        self.b_conn.setEnabled(False)
        self.info.setText(f"Connecting to {cfg.port} ...")
        run_async(self.stage.connect, cfg, on_done=self._connected, on_error=self._conn_failed)

    def _connected(self, info):
        self.b_conn.setEnabled(True)
        self.b_conn.setText("Disconnect")
        self.info.setText(info)
        self._set_enabled(True)
        self.timer.start()
        self.main.set_stage_status("Stage: connected")
        try:
            if not self.stage.is_homed():
                log.warning("Stage is not homed - press Home before moving")
        except Exception:
            pass

    def _conn_failed(self, msg):
        self.b_conn.setEnabled(True)
        self.info.setText("Connection failed")
        log.error("Zaber connect failed: %s", msg)
        QMessageBox.critical(self, "Zaber", msg)

    # ------------------------------------------------------------------ motion
    def _err(self, msg):
        self._busy = False
        log.error("Stage: %s", msg)
        QMessageBox.critical(self, "Stage", msg)

    def _run(self, fn, *a):
        if not self.stage.connected:
            return
        self._busy = True
        run_async(fn, *a, on_done=lambda _: setattr(self, "_busy", False), on_error=self._err)

    def home(self):
        log.info("Homing stage")
        self._run(self.stage.home)

    def stop(self):
        try:
            self.stage.stop()
        except Exception as e:
            log.error("Stop failed: %s", e)

    def jog(self, dx, dy):
        s = float(self.step.currentText())
        self._run(self.stage.move_rel, dx * s, dy * s)

    def move_to(self, x, y):
        c = self.main.project.calib
        if not (c.x_min <= x <= c.x_max and c.y_min <= y <= c.y_max):
            QMessageBox.warning(self, "Stage", f"({x:.3f}, {y:.3f}) is outside the travel limits")
            return
        self._run(self.stage.move_abs, x, y)

    def go_to_well(self):
        p = self.main.project
        try:
            r, c = parse_well_name(self.goto_well.text())
            sx, sy = p.calib.plate_to_stage(p.plate, np.array([p.plate.well_center(r, c)]))[0]
        except ValueError as e:
            QMessageBox.warning(self, "Stage", str(e))
            return
        log.info("Moving to well %s at stage (%.3f, %.3f)", self.goto_well.text().upper(), sx, sy)
        self.move_to(float(sx), float(sy))

    def read_limits(self):
        try:
            (x0, x1), (y0, y1) = self.stage.travel_limits()
        except Exception as e:
            QMessageBox.warning(self, "Stage", f"Could not read limits: {e}")
            return
        self.xmin.setValue(x0); self.xmax.setValue(x1)
        self.ymin.setValue(y0); self.ymax.setValue(y1)
        log.info("Travel limits X %.3f..%.3f, Y %.3f..%.3f mm", x0, x1, y0, y1)

    def poll(self):
        z = self.main.focus
        if z.connected:
            try:
                self.z_pos.setText(f"Z {z.position():9.4f} mm")
            except Exception as e:
                self.z_pos.setText(f"(Z unavailable: {e})")
        if not self.stage.connected:
            return
        try:
            x, y = self.stage.position()
            self.pos.setText(f"X {x:9.4f}   Y {y:9.4f} mm")
            self.positionChanged.emit(x, y)
            di, do = self.stage.io_state()
            self.io_lbl.setText("DI: " + " ".join(f"{i + 1}:{int(v)}" for i, v in enumerate(di)) +
                                "     DO: " + " ".join(f"{i + 1}:{int(v)}" for i, v in enumerate(do)))
        except Exception as e:
            self.pos.setText(f"(position unavailable: {e})")

    # ------------------------------------------------------------------ teach
    def teach(self):
        well = self.teach_well.text().strip().upper()
        try:
            r, c = parse_well_name(well)
            pl = self.main.project.plate
            if not (0 <= r < pl.rows and 0 <= c < pl.cols):
                raise ValueError(f"{well} is not on this plate")
            x, y = self.stage.position()
        except Exception as e:
            QMessageBox.warning(self, "Teach", str(e))
            return
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).text().upper() == well:
                self.table.removeRow(row)
                break
        self._loading = True
        self._add_row(TaughtPoint(well, x, y))
        self._loading = False
        log.info("Taught %s at stage (%.4f, %.4f)", well, x, y)
        self.changed.emit()

    def remove_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            self.table.removeRow(r)
        self.changed.emit()

    def clear_points(self):
        self.table.setRowCount(0)
        self.changed.emit()


def port_clash(project, which: str) -> str:
    """Error text when two Zaber connections would open the same serial port, else ''."""
    ports = {"xy": project.zaber.port.strip()}
    w = project.wheel
    if w.mode == "per_pass" and not w.use_stage_connection:
        ports["wheel"] = w.port.strip()
    if project.focus.enabled:
        ports["z"] = project.focus.port.strip()
    names = {"xy": "XY stage", "wheel": "filter wheel", "z": "Z stage"}
    mine = ports.get(which, "")
    for k, v in ports.items():
        if k != which and v and v.lower() == mine.lower():
            return (f"The {names[which]} and the {names[k]} are both set to {mine}. Each USB connection is its "
                    f"own COM port: pick the right one (Device Manager → Ports shows them).")
    return ""


def _pair(a, b):
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.addWidget(a)
    l.addWidget(b)
    return w
