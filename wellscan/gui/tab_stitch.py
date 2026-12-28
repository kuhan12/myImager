"""Tab 5: stitch a run folder into one image per well."""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QMessageBox, QProgressBar, QPushButton, QVBoxLayout,
                               QWidget)

from ..core.project import StitchSettings
from ..core.runfile import MANIFEST, load_image, manifest_frames, read_manifest
from ..core.orient_detect import detect_orientation, is_clear_winner
from ..core.stitch import stitch_run
from .widgets import ImageView, dspin, ispin, run_async

log = logging.getLogger("wellscan")


class _LogSig(QObject):
    line = Signal(str)


class StitchTab(QWidget):
    changed = Signal()

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._loading = False
        self._cancel = threading.Event()
        self._sig = _LogSig()
        self._sig.line.connect(lambda s: log.info("Stitch: %s", s))

        left = QVBoxLayout()
        g = QGroupBox("Run")
        f = QFormLayout(g)
        self.run_dir = QLineEdit()
        b = QPushButton("…"); b.setFixedWidth(32)
        b.clicked.connect(self.choose_run)
        row = QHBoxLayout(); row.addWidget(self.run_dir, 1); row.addWidget(b)
        self.out_dir = QLineEdit()
        self.out_dir.setPlaceholderText("<run>/stitched")
        b2 = QPushButton("…"); b2.setFixedWidth(32)
        b2.clicked.connect(self.choose_out)
        row2 = QHBoxLayout(); row2.addWidget(self.out_dir, 1); row2.addWidget(b2)
        self.run_info = QLabel()
        self.run_info.setWordWrap(True)
        self.wells = QLineEdit()
        self.wells.setPlaceholderText("all wells of the run, or e.g. A1, B3, H12")
        f.addRow("Run folder", row)
        f.addRow("Output folder", row2)
        f.addRow(self.run_info)
        f.addRow("Wells", self.wells)
        left.addWidget(g)

        g = QGroupBox("Options")
        f = QFormLayout(g)
        self.refine = QCheckBox("Refine tile positions (phase correlation)")
        self.max_shift = ispin(1, 5000, 200, "px")
        self.min_resp = dspin(0, 1, 0.05, 3, 0.01)
        self.blend = QComboBox(); self.blend.addItems(["feather", "none"])
        self.scale = dspin(0.05, 1.0, 1.0, 2, 0.05)
        self.mask = QCheckBox("Mask outside round wells")
        self.fmt = QComboBox(); self.fmt.addItems(["tif", "png"])
        self.ref_ch = QComboBox(); self.ref_ch.setEditable(True)
        self.ref_ch.setToolTip("Channel whose images are used to register the tiles; the other channels reuse "
                               "its positions so all channels stay aligned. Pick the channel with most "
                               "structure (e.g. brightfield).")
        self.each_ch = QCheckBox("Register every channel separately")
        self.each_ch.setToolTip("For one-pass-per-channel runs if stage repeatability between passes is poor. "
                                "Channels may then shift relative to each other.")
        self.mc_tiff = QCheckBox("Also write multi-channel TIFF per well (ImageJ)")
        f.addRow(self.refine)
        f.addRow("Max correction", self.max_shift)
        f.addRow("Min correlation", self.min_resp)
        f.addRow("Blending", self.blend)
        f.addRow("Output scale", self.scale)
        f.addRow(self.mask)
        f.addRow("Output format", self.fmt)
        f.addRow("Reference channel", self.ref_ch)
        f.addRow(self.each_ch)
        f.addRow(self.mc_tiff)
        note = QLabel("Orientation, pixel size and well geometry are taken from the run's manifest. To fix "
                      "them after the fact, edit the Plate tab and use 'Restitch with current optics'.")
        note.setWordWrap(True)
        note.setStyleSheet("color:gray")
        f.addRow(note)
        self.use_current = QCheckBox("Restitch with current optics/orientation")
        f.addRow(self.use_current)
        left.addWidget(g)

        self.b_orient = QPushButton("Detect orientation from this run…")
        self.b_orient.setToolTip("Tries all 8 rotation/mirror settings on the tiles of one well and picks the one\n"
                                 "whose neighbouring tiles match. Also measures the real µm/pixel.\n"
                                 "Needs the raw tiles, a well with several overlapping tiles and some structure.")
        self.b_orient.clicked.connect(self.detect_orientation)
        left.addWidget(self.b_orient)
        self.b_run = QPushButton("Stitch")
        self.b_run.setStyleSheet("font-weight:bold")
        self.b_cancel = QPushButton("Cancel")
        self.b_run.clicked.connect(self.start)
        self.b_cancel.clicked.connect(self._cancel.set)
        self.prog = QProgressBar()
        left.addWidget(self.b_run)
        left.addWidget(self.b_cancel)
        left.addWidget(self.prog)
        left.addStretch(1)

        right = QHBoxLayout()
        self.results = QListWidget()
        self.results.setMaximumWidth(200)
        self.results.currentTextChanged.connect(self.show_result)
        self.view = ImageView()
        self.view.crosshair = False
        right.addWidget(self.results)
        right.addWidget(self.view, 1)

        lay = QHBoxLayout(self)
        lw = QWidget(); lw.setLayout(left); lw.setMaximumWidth(430)
        lay.addWidget(lw)
        lay.addLayout(right, 1)
        self.run_dir.editingFinished.connect(lambda: self.set_run_dir(self.run_dir.text()))
        for w in (self.refine, self.mask, self.each_ch, self.mc_tiff):
            w.toggled.connect(self._edited)
        self.ref_ch.currentTextChanged.connect(self._edited)
        for w in (self.max_shift, self.min_resp, self.scale):
            w.valueChanged.connect(self._edited)
        for w in (self.blend, self.fmt):
            w.currentIndexChanged.connect(self._edited)
        self._out_paths = {}

    def load(self, project):
        self._loading = True
        try:
            s = project.stitch
            self.refine.setChecked(s.refine); self.max_shift.setValue(s.max_shift_px)
            self.min_resp.setValue(s.min_response); self.blend.setCurrentText(s.blend)
            self.scale.setValue(s.output_scale); self.mask.setChecked(s.mask_round)
            self.fmt.setCurrentText(s.output_format)
            self.each_ch.setChecked(s.register_each_channel)
            self.mc_tiff.setChecked(s.multichannel_tiff)
            self._fill_channels([c.name for c in project.wheel.channels], s.reference_channel)
        finally:
            self._loading = False

    def store(self, project):
        s = project.stitch
        s.refine, s.max_shift_px, s.min_response = self.refine.isChecked(), self.max_shift.value(), self.min_resp.value()
        s.blend, s.output_scale = self.blend.currentText(), self.scale.value()
        s.mask_round, s.output_format = self.mask.isChecked(), self.fmt.currentText()
        s.reference_channel = self.ref_ch.currentText().strip() if self.ref_ch.currentIndex() != 0 else ""
        s.register_each_channel, s.multichannel_tiff = self.each_ch.isChecked(), self.mc_tiff.isChecked()

    def _fill_channels(self, names, current=""):
        was = self._loading
        self._loading = True
        self.ref_ch.clear()
        self.ref_ch.addItem("(first channel)")
        self.ref_ch.addItems([n for n in names if n])
        if current:
            self.ref_ch.setCurrentText(current)
        self._loading = was

    def _edited(self, *_):
        if not self._loading:
            self.changed.emit()

    # ------------------------------------------------------------------ run folder
    def choose_run(self):
        d = QFileDialog.getExistingDirectory(self, "Run folder (contains manifest.json)", self.run_dir.text())
        if d:
            self.set_run_dir(d)

    def choose_out(self):
        d = QFileDialog.getExistingDirectory(self, "Output folder", self.out_dir.text())
        if d:
            self.out_dir.setText(d)

    def set_run_dir(self, d):
        self.run_dir.setText(d or "")
        p = Path(d or "")
        if not (p / MANIFEST).exists():
            self.run_info.setText("<span style='color:#c62828'>No manifest.json in this folder</span>")
            return
        try:
            project, points, doc = read_manifest(p)
            n_img = len(list(p.glob("[0-9][0-9][0-9][0-9][0-9]_*")))
            wells = sorted({pt.well for pt in points if pt.well})
            frames = manifest_frames(doc, points)
            chans = []
            for fr in frames:
                if fr.channel_name and fr.channel_name not in chans:
                    chans.append(fr.channel_name)
            self._fill_channels(chans, self.main.project.stitch.reference_channel)
            ch_txt = f" · channels: {', '.join(chans)}" if chans else ""
            self.run_info.setText(f"{doc.get('created', '')} · {project.plate.name} · {len(points)} positions, "
                                  f"{len(frames)} frames, {n_img} images · {len(wells) or 'area'} wells{ch_txt}")
        except Exception as e:
            self.run_info.setText(f"<span style='color:#c62828'>{e}</span>")

    # ------------------------------------------------------------------ stitch
    def start(self):
        self.main.sync_from_ui()
        run_dir = Path(self.run_dir.text().strip())
        if not (run_dir / MANIFEST).exists():
            QMessageBox.warning(self, "Stitch", "Choose a run folder containing manifest.json")
            return
        st = StitchSettings(**vars(self.main.project.stitch))
        wells = [w.strip().upper() for w in self.wells.text().replace(";", ",").split(",") if w.strip()]
        out = self.out_dir.text().strip() or None
        if self.use_current.isChecked():
            self._override_manifest(run_dir)
        self._cancel.clear()
        self.b_run.setEnabled(False)
        self.results.clear()
        self._out_paths = {}

        def work(progress):
            return stitch_run(run_dir, out, st, wells or None,
                              progress=lambda a, b, s: progress(a, b, s),
                              log=self._sig.line.emit, cancel=self._cancel)

        run_async(work, on_done=self._done, on_error=self._err,
                  on_progress=lambda a, b, s: (self.prog.setMaximum(max(1, b)), self.prog.setValue(a)))

    def detect_orientation(self):
        run_dir = Path(self.run_dir.text().strip())
        if not (run_dir / MANIFEST).exists():
            QMessageBox.warning(self, "Orientation", "Choose a run folder containing manifest.json")
            return
        wells = [w.strip().upper() for w in self.wells.text().replace(";", ",").split(",") if w.strip()]
        self.b_orient.setEnabled(False)
        self.b_orient.setText("Detecting orientation …")

        def done(res):
            self.b_orient.setEnabled(True)
            self.b_orient.setText("Detect orientation from this run…")
            self._orientation_result(run_dir, res)

        def err(msg):
            self.b_orient.setEnabled(True)
            self.b_orient.setText("Detect orientation from this run…")
            QMessageBox.warning(self, "Orientation", msg)
        run_async(detect_orientation, run_dir, wells[0] if wells else None, log=self._sig.line.emit,
                  on_done=done, on_error=err)

    def _orientation_result(self, run_dir: Path, res):
        best = res[0]
        project, _, _ = read_manifest(run_dir)
        o = project.optics
        side = "below" if o.camera_side == "bottom" else "above"
        rows = "".join(f"<tr><td>{x.label}</td><td align=right>{x.score:.3f}</td></tr>" for x in res[:4])
        txt = (f"<p>Camera position in this run: <b>{side} the plate</b>.<br>"
               f"Best setting: <b>Image rotation {best.rot90 * 90}° CCW, Mirror {'on' if best.mirror else 'off'}</b>"
               f"<br>(run used: {o.rot90 * 90}° CCW, mirror {'on' if o.mirror else 'off'})</p>"
               f"<table cellspacing=6><tr><th align=left>setting</th><th>match score</th></tr>{rows}</table>")
        if not is_clear_winner(res):
            txt += ("<p style='color:#c62828'>No clear winner. The tiles may have too little structure or overlap, "
                    "or the calibration (Stage tab) does not match where the stage really went - re-teach A1, "
                    "A12 and H1 after moving the camera. Check a stitched result before trusting this.</p>")
        um = best.um_per_px
        use_um = um > 0 and abs(um / o.object_pixel_um() - 1) > 0.02
        if use_um:
            txt += (f"<p>Measured pixel size <b>{um:.3f} µm/px</b> (settings give {o.object_pixel_um():.3f}). "
                    f"Apply also sets <i>Scale from = Measured µm/pixel</i>.</p>")
        txt += "<p>Apply to the project and to this run's manifest (backup kept), then press Stitch?</p>"
        if QMessageBox.question(self, "Orientation", txt) != QMessageBox.Yes:
            return
        import json
        doc = json.loads((run_dir / MANIFEST).read_text())
        backup = run_dir / "manifest.orig.json"
        if not backup.exists():
            backup.write_text((run_dir / MANIFEST).read_text())
        for opt in (doc["project"]["optics"], None):
            if opt is None:
                po = self.main.project.optics
                po.rot90, po.mirror = best.rot90, best.mirror
                if use_um:
                    po.scale_mode, po.measured_um_per_px = "measured", round(um, 4)
                continue
            opt["rot90"], opt["mirror"] = best.rot90, best.mirror
            if use_um:
                opt["scale_mode"], opt["measured_um_per_px"] = "measured", round(um, 4)
        (run_dir / MANIFEST).write_text(json.dumps(doc, indent=1))
        self.main.plate_tab.load(self.main.project)
        self.main._schedule_replan()
        log.info("Orientation set to %s%s (project + %s)", best.label,
                 f", {um:.3f} µm/px" if use_um else "", run_dir / MANIFEST)

    def _override_manifest(self, run_dir: Path):
        import json
        doc = json.loads((run_dir / MANIFEST).read_text())
        cur = self.main.project.to_dict()
        doc["project"]["optics"] = cur["optics"]
        backup = run_dir / "manifest.orig.json"
        if not backup.exists():
            backup.write_text((run_dir / MANIFEST).read_text())
        (run_dir / MANIFEST).write_text(json.dumps(doc, indent=1))
        log.info("Manifest optics replaced with current settings (backup: %s)", backup.name)

    def _done(self, paths):
        self.b_run.setEnabled(True)
        if paths:
            root = Path(self.out_dir.text().strip() or Path(self.run_dir.text().strip()) / "stitched")
            folders = sorted({p.parent for p in paths})
            for folder in folders:            # one overview per channel folder
                ov = folder / "overview.png"
                if ov.exists():
                    key = ov.relative_to(root).as_posix() if folder != root else "overview"
                    self._out_paths[key] = ov
                    self.results.addItem(key)
            for p in paths:
                key = p.relative_to(root).with_suffix("").as_posix() if p.parent != root else p.stem
                self._out_paths[key] = p
                self.results.addItem(key)
            self.results.setCurrentRow(0)
        wells = {p.stem for p in paths}
        chans = {p.parent.name for p in paths}
        log.info("Stitching finished: %d wells%s", len(wells), f" x {len(chans)} channels" if len(chans) > 1 else "")

    def _err(self, msg):
        self.b_run.setEnabled(True)
        log.error("Stitching failed: %s", msg)
        QMessageBox.critical(self, "Stitch", msg)

    def show_result(self, name):
        p = self._out_paths.get(name)
        if p is None:
            return
        try:
            img = load_image(p)
            self.view.set_image(img, f"{name}  {img.shape[1]}x{img.shape[0]}")
        except Exception as e:
            log.error("Cannot show %s: %s", p, e)
