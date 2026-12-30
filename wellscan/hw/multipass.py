"""Multi-channel run with a separate filter wheel: one plate pass per channel.

The XY handshake sequence is stored once on the Zaber controller.  For every channel the PC

    1. waits until the previous pass has finished (all its frames received, stream idle),
    2. moves the filter wheel to the channel's filter,
    3. sets the channel's exposure / gain on the camera,
    4. re-arms the stored sequence -> the MCU paces the stage and camera as usual.

The MCU firmware sees DONE go high after each pass and low again when re-armed
(AUTO_CONTINUE in the reference firmware), so it runs all passes without intervention.

With simulate_mcu=True the PC itself moves the stage and fires software triggers -
a full end-to-end test without MCU wiring.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

from ..core.project import Project
from ..core.scan import Frame, ScanPoint, build_frames
from .acquisition import AcquisitionRun
from .autofocus_run import scan_focus_z

log = logging.getLogger(__name__)


class RunCancelled(Exception):
    pass


def focus_in_use(focus, project: Project) -> bool:
    """Should runs move the Z stage? (enabled, connected, and 'move before scan' on)"""
    f = project.focus
    return focus is not None and f.enabled and f.move_before_scan and focus.connected


class MultiPassRun:
    def __init__(self, stage, wheel, camera, project: Project, points: List[ScanPoint], run_dir: Path,
                 on_frame=None, on_done: Optional[Callable[[int, int], None]] = None,
                 on_status: Optional[Callable[[str], None]] = None, simulate_mcu: bool = False,
                 start_mcu: Optional[Callable[[], None]] = None, focus=None):
        self.stage, self.wheel, self.camera = stage, wheel, camera
        self.project, self.points = project, points
        self.frames: List[Frame] = build_frames(points, project.wheel)
        self.on_status = on_status or (lambda s: None)
        self.on_done = on_done
        self.simulate = simulate_mcu
        self.start_mcu = start_mcu      # called once, right after the first pass is armed
        self.focus = focus if focus_in_use(focus, project) else None
        if simulate_mcu and project.wheel.mode == "per_position":
            raise ValueError("Simulation is not available with the wheel on the stage controller")
        self.cancel_event = threading.Event()
        self.error: Optional[str] = None
        self.acq = AcquisitionRun(camera, project, points, run_dir, on_frame=on_frame, frames=self.frames)
        self._thread: Optional[threading.Thread] = None

    @property
    def received(self) -> int:
        return self.acq.received

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        self.acq.start(software_trigger=self.simulate)
        self._thread = threading.Thread(target=self._run, name="multipass", daemon=True)
        self._thread.start()

    def cancel(self):
        self.cancel_event.set()
        try:
            self.stage.stop()
        except Exception:
            pass

    # ------------------------------------------------------------------ worker
    def _check(self):
        if self.cancel_event.is_set():
            raise RunCancelled()

    def _wait_stage_idle(self, timeout_s: float = 60.0):
        t0 = time.time()
        while self.stage.stream_busy() or self.stage.is_busy():
            self._check()
            if time.time() - t0 > timeout_s:
                raise TimeoutError("stage did not become idle after the pass")
            time.sleep(0.05)

    def _wait_frames(self, target: int, timeout_s: float):
        last, t_last = self.acq.received, time.time()
        while self.acq.received < target:
            self._check()
            if self.acq.received != last:
                last, t_last = self.acq.received, time.time()
            elif time.time() - t_last > timeout_s:
                raise TimeoutError(f"no frame for {timeout_s:.0f} s ({self.acq.received}/{target}) - "
                                   "is the MCU running?")
            time.sleep(0.02)

    def _simulated_pass(self, target: int):
        settle = self.project.zaber.settle_ms / 1000.0
        f = self.project.focus
        per_well_z = self.focus is not None and f.use_map and bool(f.focus_map)
        well = None
        for p in self.points:
            self._check()
            if per_well_z and p.well and p.well != well:      # PC-paced: Z per well from the focus map
                well = p.well
                self.focus.go_focus(getattr(self, "_z_off", 0.0), z=scan_focus_z(self.project, well))
            before = self.acq.received
            self.stage.move_abs(p.stage_x, p.stage_y)
            time.sleep(settle)
            self.camera.software_trigger()
            t0 = time.time()
            while self.acq.received == before and time.time() - t0 < 5:
                time.sleep(0.005)

    def _run(self):
        """per_pass: one pass per channel (PC changes the filter in between).
        none / per_position: one pass; the stored stream does everything."""
        wheel = self.project.wheel
        chans = wheel.active_channels() if wheel.mode == "per_pass" else [None]
        target = 0
        try:
            for ci, ch in enumerate(chans):
                self._check()
                if not self.simulate:
                    self._wait_stage_idle()
                if self.focus is not None:
                    off = ch.z_offset_um if (ch is not None and self.project.focus.channel_offsets) else 0.0
                    self._z_off = off
                    self.focus.go_focus(off, z=scan_focus_z(self.project))
                if ch is not None:
                    self.on_status(f"Pass {ci + 1}/{len(chans)}: {ch.name} (filter {ch.filter_index})")
                    log.info("Pass %d/%d: channel %s, filter %d, exposure %.0f us",
                             ci + 1, len(chans), ch.name, ch.filter_index, ch.exposure_us)
                    self.wheel.move_to(ch.filter_index)
                    if wheel.settle_ms > 0:
                        time.sleep(wheel.settle_ms / 1000.0)
                    self.camera.set_exposure_gain(ch.exposure_us, ch.gain_db)
                    target += len(self.points)
                else:
                    self.on_status("Scanning")
                    target = len(self.frames)
                if self.simulate:
                    self._simulated_pass(target)
                    self._wait_frames(target, 10)
                else:
                    self.stage.arm(wheel if wheel.mode == "per_position" else None)
                    if ci == 0 and self.start_mcu is not None:
                        self.start_mcu()
                    self._wait_frames(target, wheel.pass_timeout_s)
            self.on_status(f"All {len(chans)} passes done" if len(chans) > 1 else "Scan done")
        except RunCancelled:
            self.error = "cancelled"
            self.on_status("Run cancelled")
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            log.error("Multi-pass run failed: %s", self.error)
            self.on_status(f"Run failed: {self.error}")
        finally:
            self.acq.finish()
            if self.on_done:
                self.on_done(self.acq.saved, len(self.frames))
