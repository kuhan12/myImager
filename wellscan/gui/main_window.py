"""Main window: owns the project, the hardware objects and the five workflow tabs."""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (QDockWidget, QFileDialog, QLabel, QMainWindow, QMessageBox, QTabWidget)

from .. import __version__
from ..core.project import Project
from ..core.estimate import estimate_run_s
from ..core.scan import build_frames, estimate_time_s, out_of_range, plan_scan, selected_wells
from ..hw.basler_camera import BaslerCamera
from ..hw.filter_wheel import ZaberFilterWheel
from ..hw.focus_stage import ZaberFocus
from ..hw.zaber_stage import ZaberStage
from .tab_camera import CameraTab
from .tab_filters import FiltersTab
from .tab_plate import PlateTab
from .tab_program import ProgramTab
from .tab_stage import StageTab
from .tab_stitch import StitchTab
from .tab_experiment import ExperimentTab
from .widgets import LogView, QtLogHandler

log = logging.getLogger("wellscan")


class MainWindow(QMainWindow):
    def __init__(self, project_path: str | None = None):
        super().__init__()
        self.setWindowTitle("WellScan")
        self.resize(1400, 900)
        self.project = Project()
        self.project_path: str | None = None
        self.points = []
        self.frames = []
        self.stage = ZaberStage()
        self.camera = BaslerCamera()
        self.wheel = ZaberFilterWheel()
        self.focus = ZaberFocus()
        self.last_run_dir = ""
        self._dirty = False

        # logging -> dock
        self.logview = LogView()
        self.log_handler = QtLogHandler()
        self.log_handler.bridge.message.connect(self.logview.append_message)
        root = logging.getLogger()
        root.addHandler(self.log_handler)
        root.setLevel(logging.INFO)
        dock = QDockWidget("Log", self)
        dock.setObjectName("log")
        dock.setWidget(self.logview)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)

        self.tabs = QTabWidget()
        self.plate_tab = PlateTab(self)
        self.stage_tab = StageTab(self)
        self.filters_tab = FiltersTab(self)
        self.program_tab = ProgramTab(self)
        self.camera_tab = CameraTab(self)
        self.stitch_tab = StitchTab(self)
        self.experiment_tab = ExperimentTab(self)
        self.tabs.addTab(self.plate_tab, "1 · Plate && optics")
        self.tabs.addTab(self.stage_tab, "2 · Stage && calibration")
        self.tabs.addTab(self.filters_tab, "3 · Filters && channels")
        self.tabs.addTab(self.program_tab, "4 · Program Zaber")
        self.tabs.addTab(self.camera_tab, "5 · Camera && acquisition")
        self.tabs.addTab(self.stitch_tab, "6 · Stitch")
        self.tabs.addTab(self.experiment_tab, "7 · Time-lapse experiment")
        self.setCentralWidget(self.tabs)
        self.all_tabs = [self.plate_tab, self.stage_tab, self.filters_tab, self.program_tab, self.camera_tab,
                         self.stitch_tab, self.experiment_tab]

        self.stage_status = QLabel("Stage: disconnected")
        self.cam_status = QLabel("Camera: closed")
        self.statusBar().addPermanentWidget(self.stage_status)
        self.statusBar().addPermanentWidget(self.cam_status)

        self._replan_timer = QTimer(self)
        self._replan_timer.setSingleShot(True)
        self._replan_timer.setInterval(80)
        self._replan_timer.timeout.connect(self.replan)
        for t in self.all_tabs:
            t.changed.connect(self._schedule_replan)
        self.stage_tab.positionChanged.connect(self._stage_moved)

        self._menus()
        settings = QSettings("WellScan", "WellScan")
        geo = settings.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        self._ensure_on_screen()
        path = project_path or settings.value("last_project", "")
        if path and Path(path).exists():
            self.open_project(path)
        else:
            self.load_project(Project())
        log.info("WellScan %s ready", __version__)

    def _ensure_on_screen(self):
        """Saved geometry can point at a monitor that is no longer attached -> centre on the primary screen."""
        from PySide6.QtGui import QGuiApplication
        screens = QGuiApplication.screens()
        if not screens:
            return
        if not any(sc.availableGeometry().intersects(self.frameGeometry()) for sc in screens):
            avail = QGuiApplication.primaryScreen().availableGeometry()
            self.resize(min(self.width(), avail.width()), min(self.height(), avail.height()))
            self.move(avail.center() - self.rect().center())

    # ------------------------------------------------------------------ menus
    def _menus(self):
        m = self.menuBar().addMenu("&File")
        for text, key, fn in (("&New project", QKeySequence.New, self.new_project),
                              ("&Open project…", QKeySequence.Open, lambda: self.open_project()),
                              ("&Save project", QKeySequence.Save, self.save_project),
                              ("Save project &as…", QKeySequence.SaveAs, self.save_project_as)):
            a = QAction(text, self)
            a.setShortcut(key)
            a.triggered.connect(fn)
            m.addAction(a)
        m.addSeparator()
        a = QAction("E&xit", self)
        a.triggered.connect(self.close)
        m.addAction(a)
        h = self.menuBar().addMenu("&Help")
        a = QAction("&About", self)
        a.triggered.connect(lambda: QMessageBox.about(
            self, "About WellScan",
            f"<b>WellScan {__version__}</b><br>Well-plate imaging with a Zaber XY stage and a Basler camera."
            "<br><br>Zaber positions are stored on the controller and paced by an MCU over digital IO; the "
            "camera is hardware-triggered by the same MCU."))
        h.addAction(a)

    # ------------------------------------------------------------------ project
    def load_project(self, project: Project):
        self.project = project
        for t in self.all_tabs:
            t.load(project)
        self.replan()
        self._dirty = False

    def sync_from_ui(self):
        for t in self.all_tabs:
            t.store(self.project)

    def _schedule_replan(self):
        self._dirty = True
        self._replan_timer.start()

    def replan(self):
        self.sync_from_ui()
        p = self.project
        try:
            self.points = plan_scan(p.plate, p.optics, p.scan, p.calib)
            self.frames = build_frames(self.points, p.wheel)
            n_ch = len(p.wheel.active_channels())
            fw, fh = p.optics.fov_mm()
            wells = len(selected_wells(p.plate, p.scan))
            per = len(self.points) / wells if wells and p.scan.mode == "per_well" else None
            t = estimate_run_s(p, self.points, self.frames)
            bad = len(out_of_range(self.points, p.calib))
            summary = (f"<b>{wells}</b> wells · <b>{len(self.points)}</b> positions"
                       + (f" ({per:.1f} per well)" if per else "")
                       + (f" × {n_ch} channels = <b>{len(self.frames)}</b> images" if n_ch > 1 else "")
                       + f" · FOV {fw:.2f} x {fh:.2f} mm · est. {t / 60:.1f} min")
            if bad:
                summary += f"<br><span style='color:#c62828'>{bad} positions outside stage travel</span>"
        except ValueError as e:
            self.points = []
            self.frames = []
            summary = f"<span style='color:#c62828'>{e}</span>"
        self.plate_tab.refresh(p, self.points, summary)
        self.stage_tab.refresh(p)
        self.filters_tab.refresh(p, self.points, self.frames)
        self.camera_tab.update_channel_mode(p)
        self.program_tab.refresh(p, self.points)
        self.experiment_tab.refresh(p, self.points, self.frames)
        self._update_title()

    def _stage_moved(self, x, y):
        try:
            px, py = self.project.calib.stage_to_plate(self.project.plate, np.array([[x, y]]))[0]
            self.plate_tab.preview.camera_pos = (float(px), float(py))
            self.plate_tab.preview.update()
        except Exception:
            pass

    def _update_title(self):
        name = Path(self.project_path).name if self.project_path else "untitled"
        self.setWindowTitle(f"WellScan - {name}{' *' if self._dirty else ''}")

    def new_project(self):
        if not self._confirm_discard():
            return
        self.project_path = None
        self.load_project(Project())

    def open_project(self, path: str | None = None):
        if path is None:
            if not self._confirm_discard():
                return
            path, _ = QFileDialog.getOpenFileName(self, "Open project", "", "WellScan project (*.wsp *.json)")
            if not path:
                return
        try:
            proj = Project.load(path)
        except Exception as e:
            QMessageBox.critical(self, "Open project", f"Could not open {path}:\n{e}")
            return
        self.project_path = path
        self.load_project(proj)
        QSettings("WellScan", "WellScan").setValue("last_project", path)
        log.info("Opened project %s", path)

    def save_project(self):
        if not self.project_path:
            return self.save_project_as()
        self.sync_from_ui()
        self.project.save(self.project_path)
        self._dirty = False
        self._update_title()
        QSettings("WellScan", "WellScan").setValue("last_project", self.project_path)
        log.info("Saved project %s", self.project_path)
        return True

    def save_project_as(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save project", "plate_scan.wsp", "WellScan project (*.wsp)")
        if not path:
            return False
        self.project_path = path
        return self.save_project()

    def _confirm_discard(self) -> bool:
        if not self._dirty:
            return True
        r = QMessageBox.question(self, "WellScan", "Save changes to the current project?",
                                 QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if r == QMessageBox.Save:
            return bool(self.save_project())
        return r == QMessageBox.Discard

    # ------------------------------------------------------------------ status
    def set_stage_status(self, s):
        self.stage_status.setText(s)

    def set_camera_status(self, s):
        self.cam_status.setText(s)

    def closeEvent(self, ev):
        if not self._confirm_discard():
            ev.ignore()
            return
        QSettings("WellScan", "WellScan").setValue("geometry", self.saveGeometry())
        if self.experiment_tab.run is not None and self.experiment_tab.run.active and QMessageBox.question(
                self, "WellScan", "A time-lapse experiment is running. Stop it and quit?") != QMessageBox.Yes:
            ev.ignore()
            return
        try:
            self.experiment_tab.shutdown()
        except Exception:
            pass
        try:
            self.camera_tab.stop_acq()
            self.camera.close()
        except Exception:
            pass
        try:
            self.wheel.disconnect()
            self.focus.disconnect()
            self.stage.disconnect()
        except Exception:
            pass
        logging.getLogger().removeHandler(self.log_handler)
        ev.accept()
