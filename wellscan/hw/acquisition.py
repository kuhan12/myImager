"""Acquisition run: receive hardware-triggered frames and save them in trigger order.

Frame N received from the camera is frame N of the run's frame list (one
trigger per stage position and channel).  Frames are written by a separate
writer thread so that disk speed does not stall the camera buffers.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np

from ..core.project import Project
from ..core.runfile import image_name, save_image, write_manifest
from ..core.scan import Frame, ScanPoint, build_frames, channel_pattern
from .basler_camera import BaslerCamera

log = logging.getLogger(__name__)


class AcquisitionRun:
    def __init__(self, camera: BaslerCamera, project: Project, points: List[ScanPoint], run_dir: Path,
                 on_frame: Optional[Callable[[np.ndarray, int, ScanPoint], None]] = None,
                 on_done: Optional[Callable[[int, int], None]] = None,
                 frames: Optional[List[Frame]] = None):
        self.camera, self.project, self.points = camera, project, points
        self.frames = frames if frames is not None else build_frames(points, project.wheel)
        self._by_index = {p.index: p for p in points}
        self.run_dir = Path(run_dir)
        self.on_frame, self.on_done = on_frame, on_done
        self.received = 0
        self.saved = 0
        self.extra_frames = 0
        self._q: "queue.Queue" = queue.Queue(maxsize=64)
        self._writer: Optional[threading.Thread] = None
        self._timestamps: List[int] = []
        self.t0 = 0.0
        self._lock = threading.Lock()

    def start(self, software_trigger: bool = False):
        write_manifest(self.run_dir, self.project, self.points,
                       {"camera": self.camera.cam.GetDeviceInfo().GetModelName() if self.camera.cam else ""},
                       frames=self.frames)
        ext = self.project.camera.image_format
        self._writer = threading.Thread(target=self._write_loop, args=(ext,), name="writer", daemon=True)
        self._writer.start()
        self.t0 = time.time()
        o = self.project.optics
        warns = self.camera.apply_geometry(o.binning, o.roi_w, o.roi_h)
        warns += self.camera.apply(self.project.camera, triggered=True)
        warns += self._setup_channel_exposure()
        if software_trigger:
            self.camera.set("TriggerSource", "Software")
        self.camera.start(self._on_frame, triggered=True)
        log.info("Acquisition started: %d frames (%d positions) -> %s", len(self.frames), len(self.points),
                 self.run_dir)
        return warns

    def _setup_channel_exposure(self) -> List[str]:
        """Per-channel exposure: camera sequencer (per_position) or the first channel (per_pass;
        the multi-pass runner changes it between passes)."""
        wheel = self.project.wheel
        self.camera.disable_sequencer()
        if wheel.mode == "none":
            return []
        chans = wheel.active_channels()
        if wheel.mode == "per_pass":
            self.camera.set_exposure_gain(chans[0].exposure_us, chans[0].gain_db)
            return []
        pattern = channel_pattern(wheel)
        settings = {(chans[i].exposure_us, chans[i].gain_db) for i in pattern}
        if len(settings) == 1:
            exp, gain = settings.pop()
            self.camera.set_exposure_gain(exp, gain)
            return []
        if not self.camera.has_sequencer():
            msg = ("Channels use different exposure/gain but the camera has no sequencer - "
                   f"using {chans[0].name}'s exposure for all channels")
            log.warning(msg)
            self.camera.set_exposure_gain(chans[0].exposure_us, chans[0].gain_db)
            return [msg]
        return self.camera.configure_sequencer([(chans[i].exposure_us, chans[i].gain_db) for i in pattern])

    def _on_frame(self, img: np.ndarray, fn: int, ts: int):
        if self.received >= len(self.frames):
            self.extra_frames += 1
            log.warning("Extra frame %d ignored (all %d frames captured)", fn, len(self.frames))
            return
        f = self.frames[self.received]
        p = self._by_index[f.point]
        self.received += 1
        self._timestamps.append(ts)
        self._q.put((img, p, f))
        if self.on_frame:
            self.on_frame(img, self.received, p)
        if self.received == len(self.frames):
            threading.Thread(target=self.finish, daemon=True).start()

    def _write_loop(self, ext: str):
        while True:
            item = self._q.get()
            if item is None:
                break
            img, p, f = item
            try:
                save_image(self.run_dir / image_name(p, ext, f), img)
                self.saved += 1
            except Exception as e:
                log.error("Saving point %d failed: %s", p.index, e)

    def finish(self):
        with self._lock:
            if self._writer is None:
                return
            self.camera.stop()
            self._q.put(None)
            self._writer.join()
            self._writer = None
        dt = time.time() - self.t0
        log.info("Acquisition finished: %d/%d frames saved in %.1f s", self.saved, len(self.frames), dt)
        self.camera.disable_sequencer()
        if self.on_done:
            self.on_done(self.saved, len(self.frames))

    @property
    def active(self) -> bool:
        return self._writer is not None
