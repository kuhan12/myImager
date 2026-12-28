"""Reusable Qt widgets: plate preview, image view, log console, worker helper."""
from __future__ import annotations

import logging
import math
import traceback
from typing import Callable, List, Optional, Set, Tuple

import numpy as np
from PySide6.QtCore import QObject, QPointF, QRectF, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QDoubleSpinBox, QPlainTextEdit, QSpinBox, QWidget)

from ..core.optics import OpticsDef
from ..core.plate import PlateDef, parse_well_name, well_name
from ..core.scan import ScanPoint


# ----------------------------------------------------------------- form helpers
def dspin(lo, hi, val, dec=3, step=0.1, suffix="") -> QDoubleSpinBox:
    w = QDoubleSpinBox()
    w.setRange(lo, hi)
    w.setDecimals(dec)
    w.setSingleStep(step)
    w.setValue(val)
    w.setKeyboardTracking(False)
    if suffix:
        w.setSuffix(" " + suffix)
    return w


def ispin(lo, hi, val, suffix="") -> QSpinBox:
    w = QSpinBox()
    w.setRange(lo, hi)
    w.setValue(val)
    w.setKeyboardTracking(False)
    if suffix:
        w.setSuffix(" " + suffix)
    return w


# ----------------------------------------------------------------- background work
class _Signals(QObject):
    done = Signal(object)
    error = Signal(str)
    progress = Signal(int, int, str)


class Worker(QRunnable):
    """Run fn(*args, progress=cb) in the thread pool; results come back on the GUI thread."""

    def __init__(self, fn: Callable, *args, with_progress=False, **kw):
        super().__init__()
        self.fn, self.args, self.kw = fn, args, kw
        self.signals = _Signals()
        self.with_progress = with_progress

    @Slot()
    def run(self):
        try:
            if self.with_progress:
                self.kw["progress"] = lambda a, b, s="": self.signals.progress.emit(int(a), int(b), str(s))
            r = self.fn(*self.args, **self.kw)
            self.signals.done.emit(r)
        except Exception as e:
            logging.getLogger("wellscan").debug(traceback.format_exc())
            self.signals.error.emit(f"{type(e).__name__}: {e}")


_ACTIVE: set = set()   # running workers: without a Python reference the signals object is
                       # garbage-collected and the done/error callbacks never arrive


def run_async(fn, *args, on_done=None, on_error=None, on_progress=None, **kw) -> Worker:
    w = Worker(fn, *args, with_progress=on_progress is not None, **kw)
    w.setAutoDelete(False)
    _ACTIVE.add(w)
    release = lambda *_: _ACTIVE.discard(w)
    if on_done:
        w.signals.done.connect(on_done)
    if on_error:
        w.signals.error.connect(on_error)
    if on_progress:
        w.signals.progress.connect(on_progress)
    w.signals.done.connect(release)       # connected last: runs after the callbacks
    w.signals.error.connect(release)
    QThreadPool.globalInstance().start(w)
    return w


# ----------------------------------------------------------------- logging
class _LogBridge(QObject):
    message = Signal(str, int)


class QtLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.bridge = _LogBridge()
        self.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.bridge.message.emit(self.format(record), record.levelno)
        except Exception:
            pass


class LogView(QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setMaximumBlockCount(5000)
        f = QFont("monospace")
        f.setStyleHint(QFont.Monospace)
        self.setFont(f)

    @Slot(str, int)
    def append_message(self, text: str, level: int):
        color = "#c62828" if level >= logging.ERROR else "#e65100" if level >= logging.WARNING else None
        if color:
            self.appendHtml(f'<span style="color:{color}">{text.replace("<", "&lt;")}</span>')
        else:
            self.appendPlainText(text)


# ----------------------------------------------------------------- plate preview
class PlatePreview(QWidget):
    """Top view of the plate: wells (click / drag to select), tiles and scan path."""
    selectionChanged = Signal(list)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(420, 300)
        self.setMouseTracking(True)
        self.plate = PlateDef()
        self.optics = OpticsDef()
        self.points: List[ScanPoint] = []
        self.selected: Set[Tuple[int, int]] = set()
        self.all_selected = True
        self.camera_pos: Optional[Tuple[float, float]] = None   # plate coords under camera
        self.show_tiles = True
        self.show_path = True
        self._drag_start = None
        self._drag_now = None
        self._hover = ""

    def set_data(self, plate, optics, points, selected_names: List[str]):
        from ..core.plate import parse_well_name
        self.plate, self.optics, self.points = plate, optics, points
        self.all_selected = not selected_names
        self.selected = set()
        for n in selected_names:
            try:
                self.selected.add(parse_well_name(n))
            except ValueError:
                pass
        self.update()

    # geometry
    def _xf(self):
        m = 24
        sx = (self.width() - 2 * m) / self.plate.length
        sy = (self.height() - 2 * m) / self.plate.width
        s = min(sx, sy)
        ox = (self.width() - s * self.plate.length) / 2
        oy = (self.height() - s * self.plate.width) / 2
        return s, ox, oy

    def to_px(self, x, y) -> QPointF:
        s, ox, oy = self._xf()
        return QPointF(ox + x * s, oy + y * s)

    def to_mm(self, px, py):
        s, ox, oy = self._xf()
        return (px - ox) / s, (py - oy) / s

    def well_at(self, x, y):
        p = self.plate
        c = round((x - p.a1_x) / p.pitch_x)
        r = round((y - p.a1_y) / p.pitch_y)
        if 0 <= r < p.rows and 0 <= c < p.cols:
            cx, cy = p.well_center(r, c)
            if abs(x - cx) <= p.pitch_x / 2 and abs(y - cy) <= p.pitch_y / 2:
                return r, c
        return None

    def is_selected(self, rc):
        return self.all_selected or rc in self.selected

    # painting
    def paintEvent(self, ev):
        qp = QPainter(self)
        qp.setRenderHint(QPainter.Antialiasing)
        qp.fillRect(self.rect(), QColor("#20232a"))
        p = self.plate
        s, ox, oy = self._xf()
        qp.setPen(QPen(QColor("#9aa4b2"), 1.5))
        qp.setBrush(QColor("#2d313a"))
        qp.drawRoundedRect(QRectF(ox, oy, p.length * s, p.width * s), 6, 6)
        # labels
        qp.setPen(QColor("#9aa4b2"))
        f = qp.font()
        f.setPointSizeF(max(5.0, min(9.0, p.pitch_x * s * 0.45)))
        qp.setFont(f)
        step = 1 if p.cols <= 24 else 4
        for c in range(0, p.cols, step):
            pt = self.to_px(*p.well_center(0, c))
            qp.drawText(QRectF(pt.x() - 15, oy + 1, 30, max(10, p.a1_y * s - p.pitch_y * s / 2)),
                        Qt.AlignCenter, str(c + 1))
        for r in range(0, p.rows, step):
            pt = self.to_px(*p.well_center(r, 0))
            qp.drawText(QRectF(ox + 1, pt.y() - 8, max(10, p.a1_x * s - p.pitch_x * s / 2), 16),
                        Qt.AlignCenter, well_name(r, 0)[:-1])
        # wells
        d = p.well_size * s
        for r in range(p.rows):
            for c in range(p.cols):
                pt = self.to_px(*p.well_center(r, c))
                sel = self.is_selected((r, c))
                qp.setPen(QPen(QColor("#5c6370"), 1))
                qp.setBrush(QColor("#3d8bfd") if sel else QColor("#3a3f4b"))
                rect = QRectF(pt.x() - d / 2, pt.y() - d / 2, d, d)
                if p.well_shape == "round":
                    qp.drawEllipse(rect)
                else:
                    qp.drawRect(rect)
        # tiles
        if self.show_tiles and self.points:
            fw, fh = self.optics.fov_mm()
            qp.setPen(QPen(QColor(255, 200, 0, 160), 0.8))
            qp.setBrush(QColor(255, 200, 0, 28))
            for pnt in self.points:
                a = self.to_px(pnt.plate_x - fw / 2, pnt.plate_y - fh / 2)
                qp.drawRect(QRectF(a.x(), a.y(), fw * s, fh * s))
        # visiting order of the wells (number in every scanned well, when there is room)
        if self.points and d >= 14:
            order = {}
            for pnt in self.points:
                if pnt.well and pnt.well not in order:
                    order[pnt.well] = len(order) + 1
            f2 = qp.font()
            f2.setPointSizeF(max(5.0, min(10.0, d * 0.3)))
            f2.setBold(True)
            qp.setFont(f2)
            qp.setPen(QColor("#ffffff"))
            for name, k in order.items():
                pt = self.to_px(*p.well_center(*parse_well_name(name)))
                qp.drawText(QRectF(pt.x() - d / 2, pt.y() - d / 2, d, d), Qt.AlignCenter, str(k))
            qp.setFont(f)
        if self.show_path and len(self.points) > 1:
            path = QPainterPath(self.to_px(self.points[0].plate_x, self.points[0].plate_y))
            for pnt in self.points[1:]:
                path.lineTo(self.to_px(pnt.plate_x, pnt.plate_y))
            qp.setPen(QPen(QColor(255, 90, 90, 180), 1))
            qp.setBrush(Qt.NoBrush)
            qp.drawPath(path)
            st = self.to_px(self.points[0].plate_x, self.points[0].plate_y)
            qp.setBrush(QColor("#00e676"))
            qp.drawEllipse(st, 4, 4)
        # camera position
        if self.camera_pos is not None:
            fw, fh = self.optics.fov_mm()
            a = self.to_px(self.camera_pos[0] - fw / 2, self.camera_pos[1] - fh / 2)
            qp.setPen(QPen(QColor("#00e5ff"), 2))
            qp.setBrush(Qt.NoBrush)
            qp.drawRect(QRectF(a.x(), a.y(), fw * s, fh * s))
            c = self.to_px(*self.camera_pos)
            qp.drawLine(c + QPointF(-8, 0), c + QPointF(8, 0))
            qp.drawLine(c + QPointF(0, -8), c + QPointF(0, 8))
        # drag rectangle
        if self._drag_start and self._drag_now:
            qp.setPen(QPen(QColor("#ffffff"), 1, Qt.DashLine))
            qp.setBrush(QColor(255, 255, 255, 30))
            qp.drawRect(QRectF(self._drag_start, self._drag_now).normalized())
        if self._hover:
            qp.setPen(QColor("#ffffff"))
            qp.drawText(8, self.height() - 8, self._hover)
        qp.end()

    # interaction
    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self._drag_start = ev.position()
            self._drag_now = None

    def mouseMoveEvent(self, ev):
        x, y = self.to_mm(ev.position().x(), ev.position().y())
        w = self.well_at(x, y)
        self._hover = f"{well_name(*w) if w else ''}   plate x={x:.2f} y={y:.2f} mm"
        if self._drag_start is not None:
            self._drag_now = ev.position()
        self.update()

    def mouseReleaseEvent(self, ev):
        if ev.button() != Qt.LeftButton or self._drag_start is None:
            return
        if self.all_selected:
            self.selected = set(self.plate.all_wells())
            self.all_selected = False
        start, end = self._drag_start, ev.position()
        self._drag_start = self._drag_now = None
        if (start - end).manhattanLength() < 5:
            w = self.well_at(*self.to_mm(end.x(), end.y()))
            if w:
                self.selected ^= {w}
        else:
            x0, y0 = self.to_mm(min(start.x(), end.x()), min(start.y(), end.y()))
            x1, y1 = self.to_mm(max(start.x(), end.x()), max(start.y(), end.y()))
            box = {(r, c) for (r, c) in self.plate.all_wells()
                   if x0 <= self.plate.well_center(r, c)[0] <= x1 and y0 <= self.plate.well_center(r, c)[1] <= y1}
            add = not box.issubset(self.selected)   # drag toggles the whole box
            self.selected = (self.selected | box) if add else (self.selected - box)
        self._emit()

    def set_all(self, on: bool):
        self.all_selected = on
        self.selected = set()
        self._emit()

    def invert(self):
        cur = set(self.plate.all_wells()) if self.all_selected else self.selected
        self.all_selected = False
        self.selected = set(self.plate.all_wells()) - cur
        self._emit()

    def _emit(self):
        if not self.all_selected and len(self.selected) == self.plate.rows * self.plate.cols:
            self.all_selected = True
            self.selected = set()
        names = [] if self.all_selected else [well_name(r, c) for r, c in sorted(self.selected)]
        if not self.all_selected and not names:
            names = ["-"]        # explicit "nothing selected" marker
        self.selectionChanged.emit(names)
        self.update()


# ----------------------------------------------------------------- image view
def to_qimage(img: np.ndarray, max_dim: int = 1400) -> Tuple[QImage, int]:
    """Downsample + convert to 8-bit QImage. Returns (qimage, decimation)."""
    k = max(1, math.ceil(max(img.shape[:2]) / max_dim))
    v = img[::k, ::k]
    if v.ndim == 3:
        v = v[..., 0]
    if v.dtype != np.uint8:
        hi = float(np.percentile(v, 99.9)) or 1.0
        v = np.clip(v.astype(np.float32) * (255.0 / hi), 0, 255).astype(np.uint8)
    v = np.ascontiguousarray(v)
    q = QImage(v.data, v.shape[1], v.shape[0], v.strides[0], QImage.Format_Grayscale8).copy()
    return q, k


class ImageView(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(320, 240)
        self.qimg: Optional[QImage] = None
        self.crosshair = True
        self.info = ""

    def set_image(self, img: Optional[np.ndarray], info: str = ""):
        if img is None:
            self.qimg = None
        else:
            self.qimg, _ = to_qimage(img)
        self.info = info
        self.update()

    def paintEvent(self, ev):
        qp = QPainter(self)
        qp.fillRect(self.rect(), QColor("#111"))
        if self.qimg is not None:
            iw, ih = self.qimg.width(), self.qimg.height()
            s = min(self.width() / iw, self.height() / ih)
            w, h = iw * s, ih * s
            r = QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)
            qp.setRenderHint(QPainter.SmoothPixmapTransform)
            qp.drawImage(r, self.qimg)
            if self.crosshair:
                qp.setPen(QPen(QColor(0, 229, 255, 180), 1))
                c = r.center()
                qp.drawLine(QPointF(r.left(), c.y()), QPointF(r.right(), c.y()))
                qp.drawLine(QPointF(c.x(), r.top()), QPointF(c.x(), r.bottom()))
        else:
            qp.setPen(QColor("#777"))
            qp.drawText(self.rect(), Qt.AlignCenter, "No image")
        if self.info:
            qp.setPen(QColor("#fff"))
            qp.drawText(8, 18, self.info)
        qp.end()
