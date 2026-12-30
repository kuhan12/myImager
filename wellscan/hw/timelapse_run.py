"""Time-lapse orchestration: repeat the plate scan every interval for the experiment duration.

For every time point k (planned start = first start + k * interval):

    1. wait for the planned time (late time points start immediately and are logged),
    2. MCU mode: wait until the MCU is idle, arm the stored stage sequence, send 'S',
    3. acquire all frames into t<k>/ (MultiPassRun: also handles per-pass filter changes),
    4. hand the folder to a background stitcher, so the next time point is never delayed:
       stitch -> optional time-stamped JPEGs -> optional deletion of the raw tiles.

When all time points are done (or the experiment is stopped) the stitcher queue is finished and
the per-well and whole-plate videos are made.
"""
from __future__ import annotations

import datetime as dt
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

from ..core.project import Project
from ..core.scan import ScanPoint, selected_wells
from ..core.stitch import stitch_run
from ..core.timelapse import (ExperimentLog, delete_tiles, make_videos, save_stamped, timepoint_dir,
                              timepoint_offsets_s)
from .autofocus_run import refocus_drift
from .multipass import MultiPassRun

log = logging.getLogger(__name__)


class TimeLapseRun:
    def __init__(self, stage, wheel, camera, project: Project, points: List[ScanPoint], exp_dir: Path,
                 mcu=None, on_status: Optional[Callable[[str], None]] = None,
                 on_progress: Optional[Callable[[int, int], None]] = None,
                 on_frame=None, on_done: Optional[Callable[[str], None]] = None, focus=None):
        self.stage, self.wheel, self.camera, self.mcu = stage, wheel, camera, mcu
        self.focus = focus
        self.project, self.points = project, points
        self.exp = project.experiment
        self.exp_dir = Path(exp_dir)
        self.on_status = on_status or (lambda s: None)
        self.on_progress = on_progress or (lambda k, n: None)
        self.on_frame, self.on_done = on_frame, on_done
        self.cancel_event = threading.Event()
        self.elog = ExperimentLog(self.exp_dir)
        self.current: Optional[MultiPassRun] = None
        self.result = ""
        self._thread: Optional[threading.Thread] = None
        self._jobs: "queue.Queue" = queue.Queue()
        self._stitcher: Optional[threading.Thread] = None

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        self.exp_dir.mkdir(parents=True, exist_ok=True)
        self.elog.create(self.project, len(self.points))
        self._stitcher = threading.Thread(target=self._stitch_loop, name="tl-stitch", daemon=True)
        self._stitcher.start()
        self._thread = threading.Thread(target=self._run, name="timelapse", daemon=True)
        self._thread.start()

    def cancel(self):
        """Stop after the current scan (the scan itself is stopped too)."""
        self.cancel_event.set()
        if self.current is not None and self.current.active:
            self.current.cancel()

    # ------------------------------------------------------------------ main loop
    def _sleep_until(self, t_target: float, label: str) -> bool:
        while True:
            left = t_target - time.time()
            if left <= 0:
                return True
            if self.cancel_event.is_set():
                return False
            h, r = divmod(int(left), 3600)
            m, s = divmod(r, 60)
            self.on_status(f"{label} in {h:d}:{m:02d}:{s:02d}")
            time.sleep(min(0.5, left))

    def _run(self):
        offsets = timepoint_offsets_s(self.exp)
        n = len(offsets)
        sim = self.exp.trigger == "simulate"
        t_first = time.time() + self.exp.start_delay_min * 60.0
        t0_clock = None
        done = 0
        try:
            for k, off in enumerate(offsets):
                if not self._sleep_until(t_first + off, f"Time point {k + 1}/{n}"):
                    break
                late = time.time() - (t_first + off)
                if late > 5:
                    log.warning("Time point %d starts %.0f s late (the previous scan took longer than the "
                                "interval)", k + 1, late)
                if self.mcu is not None and not sim:
                    self.on_status(f"Time point {k + 1}/{n}: waiting for the MCU to become idle")
                    if not self.mcu.wait_idle(150.0, self.cancel_event):
                        if self.cancel_event.is_set():
                            break
                        raise TimeoutError("The MCU did not become idle (no 'RUN done' received)")
                dz_um = None
                fz = self.project.focus
                if fz.af_timepoint and fz.enabled and self.focus is not None and self.focus.connected:
                    self.on_status(f"Time point {k + 1}/{n}: autofocus")
                    try:
                        chans = self.project.wheel.active_channels()
                        exp = chans[0].exposure_us if self.project.wheel.mode != "none" else \
                            self.project.camera.exposure_us
                        self.camera.set_exposure_gain(exp, chans[0].gain_db if self.project.wheel.mode != "none"
                                                      else self.project.camera.gain_db)
                        dz_um = refocus_drift(self.stage, self.focus, self.camera, self.project, self.cancel_event)
                    except Exception as e:
                        log.error("Drift autofocus failed: %s - keeping the previous focus", e)
                start = dt.datetime.now()
                t0_clock = t0_clock or start
                run_dir = timepoint_dir(self.exp_dir, k)
                self.on_status(f"Time point {k + 1}/{n}: scanning")
                start_mcu = None
                if self.mcu is not None and not sim:
                    start_mcu = self.mcu.start_run
                elif self.exp.trigger == "manual" and not sim:
                    start_mcu = lambda: self.on_status(f"Time point {k + 1}/{n}: press START on the MCU")
                finished = threading.Event()
                saved = [0, 0]

                def _done(s, t, saved=saved, finished=finished):
                    saved[0], saved[1] = s, t
                    finished.set()
                run = MultiPassRun(self.stage, self.wheel, self.camera, self.project, self.points, run_dir,
                                   on_frame=self.on_frame, on_done=_done,
                                   on_status=lambda s, k=k: self.on_status(f"Time point {k + 1}/{n}: {s}"),
                                   simulate_mcu=sim, start_mcu=start_mcu, focus=self.focus)
                self.current = run
                run.start()
                while not finished.wait(0.2):
                    if self.cancel_event.is_set() and run.active:
                        run.cancel()
                end = dt.datetime.now()
                if self.mcu is not None and not sim and not self.mcu.end_run():
                    log.warning("The MCU did not report 'RUN done' after the time point")
                entry = {"index": k, "dir": run_dir.name, "planned_s": off,
                         "start": start.isoformat(timespec="seconds"), "end": end.isoformat(timespec="seconds"),
                         "elapsed_s": (start - t0_clock).total_seconds(), "frames": saved[1], "saved": saved[0],
                         "error": run.error or "", "stitched": False,
                         "focus_mm": self.project.focus.focus_mm, "drift_um": dz_um}
                self.elog.add(entry)
                log.info("Time point %d/%d: %d/%d frames in %.0f s", k + 1, n, saved[0], saved[1],
                         (end - start).total_seconds())
                done += 1
                self.on_progress(done, n)
                if run.error == "cancelled" or self.cancel_event.is_set():
                    break
                if run.error:
                    log.error("Time point %d failed (%s) - continuing with the next one", k + 1, run.error)
                    continue
                if self.exp.stitch_each:
                    self._jobs.put((k, run_dir, entry["elapsed_s"], start))
            self.result = "stopped" if self.cancel_event.is_set() else "finished"
        except Exception as e:
            self.result = f"failed: {type(e).__name__}: {e}"
            log.error("Time-lapse %s", self.result)
        finally:
            self.current = None
            self.on_status("Finishing stitching ..." if self.exp.stitch_each else "")
            self._jobs.put(None)
            if self._stitcher is not None:
                self._stitcher.join()
            if self.exp.make_videos and self.exp.stitch_each and done:
                try:
                    self.on_status("Making videos ...")
                    make_videos(self.exp_dir, self.exp)
                except Exception as e:
                    log.error("Making videos failed: %s", e)
            msg = f"Time-lapse {self.result}: {done}/{len(offsets)} time points -> {self.exp_dir}"
            log.info(msg)
            self.on_status(msg)
            if self.on_done:
                self.on_done(msg)

    # ------------------------------------------------------------------ background stitching
    def _stitch_loop(self):
        while True:
            job = self._jobs.get()
            if job is None:
                break
            k, run_dir, elapsed, start = job
            try:
                out = stitch_run(run_dir, log=lambda s: log.debug("stitch t%d: %s", k, s))
                expected = len(selected_wells(self.project.plate, self.project.scan))
                ok = len({p.stem for p in out}) >= expected > 0     # every well stitched
                if ok and self.exp.save_stamped:
                    save_stamped(run_dir, self.exp, elapsed, start)
                deleted = 0
                if ok and self.exp.delete_tiles:
                    deleted = delete_tiles(run_dir)
                if self.exp.delete_tiles and not ok:
                    log.warning("Time point %d: not every well stitched - raw tiles kept", k + 1)
                self.elog.update(k, stitched=ok, tiles_deleted=deleted > 0)
                log.info("Time point %d stitched: %d image(s)%s", k + 1, len(out),
                         f", {deleted} raw tiles deleted" if deleted else "")
            except Exception as e:
                log.error("Stitching time point %d failed: %s (raw tiles kept)", k + 1, e)
