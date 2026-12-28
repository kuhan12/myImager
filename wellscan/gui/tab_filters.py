"""Tab: filter wheel connection and imaging channels (multi-channel acquisition)."""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ..core.project import Channel
from ..hw.zaber_stage import list_serial_ports
from .widgets import dspin, ispin, run_async

log = logging.getLogger("wellscan")

MODES = [("No filter wheel (single channel)", "none"),
         ("Separate wheel - one pass per channel", "per_pass"),
         ("Wheel on XY controller - all channels per position", "per_position")]
ORDERS = [("Serpentine 1,2,3,3,2,1 (fewer wheel moves)", "serpentine"), ("Cyclic 1,2,3,1,2,3", "cyclic")]
COLS = ["On", "Name", "Filter #", "Exposure (µs)", "Gain (dB)", "Offset x (px)", "Offset y (px)",
        "Z offset (µm)", ""]


class FiltersTab(QWidget):
    changed = Signal()

    def __init__(self, main):
        super().__init__()
        self.main = main
        self.wheel = main.wheel
        self._loading = False

        left = QVBoxLayout()
        g = QGroupBox("Filter wheel")
        gv = QVBoxLayout(g)
        f = QFormLayout()
        self.mode = QComboBox()
        for t, _ in MODES:
            self.mode.addItem(t)
        self.mode_help = QLabel()
        self.mode_help.setWordWrap(True)
        self.mode_help.setStyleSheet("color:gray")
        self.same_conn = QCheckBox("On the stage's serial connection (daisy chain) - untick for its own USB")
        self.port = QComboBox(); self.port.setEditable(True); self.port.addItems(list_serial_ports())
        self.addr = ispin(1, 99, 2)
        self.axis = ispin(1, 9, 1)
        self.b_conn = QPushButton("Connect wheel")
        self.b_conn.clicked.connect(self.toggle_connect)
        self.info = QLabel("Not connected")
        self.info.setWordWrap(True)
        f.addRow("Mode", self.mode)
        gv.addLayout(f)
        gv.addWidget(self.mode_help)
        f = QFormLayout()
        gv.addLayout(f)
        f.addRow(self.same_conn)
        f.addRow("Own serial port", self.port)
        f.addRow("Device address", self.addr)
        f.addRow("Axis", self.axis)
        f.addRow(self.b_conn)
        f.addRow(self.info)
        left.addWidget(g)

        g = QGroupBox("Wheel motion")
        f = QFormLayout(g)
        self.index_dist = dspin(1, 360, 60, 3, 1, "°")
        self.angle_off = dspin(-360, 360, 0, 3, 0.1, "°")
        self.speed = dspin(1, 5000, 360, 0, 10, "°/s")
        self.settle = dspin(0, 5000, 30, 0, 5, "ms")
        self.order = QComboBox()
        for t, _ in ORDERS:
            self.order.addItem(t)
        self.timeout = dspin(5, 3600, 120, 0, 10, "s")
        b_read = QPushButton("Read spacing from wheel")
        b_read.clicked.connect(self.read_spacing)
        self.b_home = QPushButton("Home wheel")
        self.b_home.clicked.connect(lambda: self._wheel_call(self.wheel.home, "Wheel homed"))
        f.addRow("Angle between filters", self.index_dist)
        f.addRow("Angle of filter 1", self.angle_off)
        f.addRow("Wheel speed (in stream)", self.speed)
        f.addRow("Settle after filter change", self.settle)
        f.addRow("Channel order", self.order)
        f.addRow("Pass timeout (no frames)", self.timeout)
        f.addRow(_pair(b_read, self.b_home))
        left.addWidget(g)
        left.addStretch(1)

        right = QVBoxLayout()
        g = QGroupBox("Channels (enabled rows are imaged in this order)")
        v = QVBoxLayout(g)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().setVisible(False)
        v.addWidget(self.table, 1)
        row = QHBoxLayout()
        for text, fn in (("Add", self.add_channel), ("Remove", self.remove_channel),
                         ("Up", lambda: self.move_row(-1)), ("Down", lambda: self.move_row(1))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)
        note = QLabel("“Go” moves the wheel to the channel's filter and sets its exposure/gain on the camera, "
                      "so you can check focus and brightness in the live view (and moves Z to focus + the channel's "
                      "Z offset). Offsets x/y shift a channel when stitching (filter-wedge / chromatic shift) - "
                      "measure them on a bead or edge sample. Z offsets are applied in the one-pass-per-channel "
                      "mode only.")
        note.setWordWrap(True)
        note.setStyleSheet("color:gray")
        v.addWidget(note)
        right.addWidget(g, 1)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        right.addWidget(self.summary)

        lay = QHBoxLayout(self)
        lw = QWidget(); lw.setLayout(left); lw.setMaximumWidth(480)
        lay.addWidget(lw)
        lay.addLayout(right, 1)

        self.mode.currentIndexChanged.connect(self._edited)
        self.order.currentIndexChanged.connect(self._edited)
        self.same_conn.toggled.connect(self._edited)
        for w in (self.addr, self.axis):
            w.valueChanged.connect(self._edited)
        for w in (self.index_dist, self.angle_off, self.speed, self.settle, self.timeout):
            w.valueChanged.connect(self._edited)
        self.port.currentTextChanged.connect(self._edited)

    # ------------------------------------------------------------------ model
    def load(self, project):
        self._loading = True
        try:
            w = project.wheel
            self.mode.setCurrentIndex([m for _, m in MODES].index(w.mode))
            self.same_conn.setChecked(w.use_stage_connection)
            if w.port:
                self.port.setCurrentText(w.port)
            self.addr.setValue(w.device_address); self.axis.setValue(w.axis)
            self.index_dist.setValue(w.index_dist_deg); self.angle_off.setValue(w.angle_offset_deg)
            self.speed.setValue(w.speed_deg_s); self.settle.setValue(w.settle_ms)
            self.order.setCurrentIndex([m for _, m in ORDERS].index(w.channel_order))
            self.timeout.setValue(w.pass_timeout_s)
            self.table.setRowCount(0)
            for c in w.channels:
                self._add_row(c)
        finally:
            self._loading = False
        self._update_enabled()

    def store(self, project):
        w = project.wheel
        w.mode = MODES[self.mode.currentIndex()][1]
        w.use_stage_connection = self.same_conn.isChecked()
        w.port = self.port.currentText().strip()
        w.device_address, w.axis = self.addr.value(), self.axis.value()
        w.index_dist_deg, w.angle_offset_deg = self.index_dist.value(), self.angle_off.value()
        w.speed_deg_s, w.settle_ms = self.speed.value(), self.settle.value()
        w.channel_order = ORDERS[self.order.currentIndex()][1]
        w.pass_timeout_s = self.timeout.value()
        chans = [self._row_channel(r) for r in range(self.table.rowCount())]
        w.channels = chans or [Channel()]

    def _edited(self, *_):
        if self._loading:
            return
        self._update_enabled()
        self.changed.emit()

    def _update_enabled(self):
        mode = MODES[self.mode.currentIndex()][1]
        separate = mode == "per_pass"
        self.same_conn.setEnabled(separate)
        self.port.setEnabled(separate and not self.same_conn.isChecked())
        self.addr.setEnabled(separate)
        self.axis.setEnabled(mode != "none")
        self.b_conn.setEnabled(mode != "none")
        self.speed.setEnabled(mode == "per_position")
        self.order.setEnabled(mode == "per_position")
        self.timeout.setEnabled(separate)
        self.mode_help.setText({
            "none": "Single channel. Exposure and gain come from the Camera tab.",
            "per_pass": "The stored XY sequence is run once per channel. Between passes the PC moves the wheel, "
                        "sets the channel's exposure and re-arms the stage (Camera tab → Start). Works with any "
                        "Zaber wheel; the MCU needs AUTO_CONTINUE (reference firmware).",
            "per_position": "The controller moves the wheel inside the stored sequence, all channels are captured "
                            "at each position (most time-efficient, best channel registration). The camera "
                            "sequencer switches exposure/gain per frame. Wheel must be an axis of the XY "
                            "controller (set its axis number).",
        }[mode])

    # ------------------------------------------------------------------ table
    def _add_row(self, c: Channel):
        r = self.table.rowCount()
        self.table.insertRow(r)
        on = QCheckBox(); on.setChecked(c.enabled); on.toggled.connect(self._edited)
        holder = QWidget(); hl = QHBoxLayout(holder); hl.setContentsMargins(6, 0, 0, 0); hl.addWidget(on)
        self.table.setCellWidget(r, 0, holder)
        name = QLineEdit(c.name); name.editingFinished.connect(self._edited)
        self.table.setCellWidget(r, 1, name)
        widgets = [ispin(1, 32, c.filter_index), dspin(10, 10_000_000, c.exposure_us, 0, 100),
                   dspin(0, 48, c.gain_db, 2, 0.5), dspin(-500, 500, c.offset_x_px, 2, 0.5),
                   dspin(-500, 500, c.offset_y_px, 2, 0.5), dspin(-5000, 5000, c.z_offset_um, 1, 1)]
        for i, w in enumerate(widgets):
            w.valueChanged.connect(self._edited)
            self.table.setCellWidget(r, 2 + i, w)
        go = QPushButton("Go")
        go.clicked.connect(lambda _=False, wdg=name: self.go_channel(wdg))
        self.table.setCellWidget(r, 8, go)

    def _row_channel(self, r: int) -> Channel:
        cw = self.table.cellWidget
        on = cw(r, 0).findChild(QCheckBox)
        return Channel(name=cw(r, 1).text().strip() or f"ch{r + 1}", filter_index=cw(r, 2).value(),
                       exposure_us=cw(r, 3).value(), gain_db=cw(r, 4).value(), enabled=on.isChecked(),
                       offset_x_px=cw(r, 5).value(), offset_y_px=cw(r, 6).value(),
                       z_offset_um=cw(r, 7).value())

    def _set_channels(self, chans):
        self._loading = True
        self.table.setRowCount(0)
        for c in chans:
            self._add_row(c)
        self._loading = False
        self.changed.emit()

    def add_channel(self):
        chans = [self._row_channel(r) for r in range(self.table.rowCount())]
        nxt = max([c.filter_index for c in chans], default=0) + 1
        chans.append(Channel(f"ch{len(chans) + 1}", nxt))
        self._set_channels(chans)

    def remove_channel(self):
        r = self.table.currentRow()
        if r < 0 or self.table.rowCount() <= 1:
            return
        chans = [self._row_channel(i) for i in range(self.table.rowCount()) if i != r]
        self._set_channels(chans)

    def move_row(self, d):
        r = self.table.currentRow()
        chans = [self._row_channel(i) for i in range(self.table.rowCount())]
        if r < 0 or not 0 <= r + d < len(chans):
            return
        chans[r], chans[r + d] = chans[r + d], chans[r]
        self._set_channels(chans)
        self.table.selectRow(r + d)

    def refresh(self, project, points, frames):
        w = project.wheel
        chans = w.active_channels()
        txt = f"<b>{len(chans)}</b> channel(s) · <b>{len(frames)}</b> frames for {len(points)} positions"
        if w.mode == "per_position" and len(chans) > 1:
            distinct = {(c.exposure_us, c.gain_db) for c in chans}
            txt += (" · camera sequencer " + ("needed (different exposures)" if len(distinct) > 1
                                              else "not needed (same exposure)"))
        names = [c.name for c in chans]
        if len(set(names)) != len(names):
            txt += "<br><span style='color:#c62828'>Channel names must be unique.</span>"
        if w.mode == "per_position" and w.axis in (project.zaber.axis_x, project.zaber.axis_y):
            txt += "<br><span style='color:#c62828'>Wheel axis equals an XY axis.</span>"
        self.summary.setText(txt)

    # ------------------------------------------------------------------ hardware
    def toggle_connect(self):
        if self.wheel.connected:
            self.wheel.disconnect()
            self.b_conn.setText("Connect wheel")
            self.info.setText("Disconnected")
            return
        self.main.sync_from_ui()
        from .tab_stage import port_clash
        clash = port_clash(self.main.project, "wheel")
        if clash:
            QMessageBox.warning(self, "Filter wheel", clash)
            return
        try:
            info = self.wheel.connect(self.main.project.wheel, self.main.stage)
        except Exception as e:
            QMessageBox.critical(self, "Filter wheel", str(e))
            return
        self.b_conn.setText("Disconnect wheel")
        self.info.setText(info)

    def _wheel_call(self, fn, ok_msg, *a):
        if not self.wheel.connected:
            QMessageBox.warning(self, "Filter wheel", "Connect the wheel first")
            return
        run_async(fn, *a, on_done=lambda _: log.info(ok_msg),
                  on_error=lambda m: QMessageBox.critical(self, "Filter wheel", m))

    def read_spacing(self):
        if not self.wheel.connected:
            QMessageBox.warning(self, "Filter wheel", "Connect the wheel first")
            return
        try:
            d = self.wheel.index_distance_deg()
            n = self.wheel.num_positions()
        except Exception as e:
            QMessageBox.warning(self, "Filter wheel", f"Could not read: {e}")
            return
        self.index_dist.setValue(d)
        log.info("Wheel: %d positions, %.3f° apart", n, d)

    def go_channel(self, name_widget):
        r = next((i for i in range(self.table.rowCount()) if self.table.cellWidget(i, 1) is name_widget), -1)
        if r < 0:
            return
        c = self._row_channel(r)
        cam = self.main.camera
        if cam.is_open:
            cam.set_exposure_gain(c.exposure_us, c.gain_db)
        self._wheel_call(self.wheel.move_to, f"Wheel at filter {c.filter_index} ({c.name})", c.filter_index)
        f, z = self.main.project.focus, self.main.focus
        if f.enabled and z.connected:
            off = c.z_offset_um if f.channel_offsets else 0.0
            run_async(z.go_focus, off, on_error=lambda m: log.error("Z move failed: %s", m))


def _pair(a, b):
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.addWidget(a)
    l.addWidget(b)
    return w
