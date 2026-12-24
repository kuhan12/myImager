"""Time-lapse: settings, schedule, time stamps, tile deletion and an emulated end-to-end run."""
import os
import time

import numpy as np
import pytest

os.environ.setdefault("PYLON_CAMEMU", "1")

from wellscan.core.project import ExperimentSettings, Project
from wellscan.core.scan import plan_scan
from wellscan.core.timelapse import (draw_stamp, format_elapsed, stamp_lines, timepoint_offsets_s)


def test_experiment_settings_roundtrip():
    p = Project()
    p.experiment.interval_min = 15
    p.experiment.duration_h = 2
    p.experiment.well_names = {"a1": "Control", "B2": "  "}
    q = Project.from_dict(p.to_dict())
    assert q.experiment.n_timepoints() == 9
    assert q.experiment.label("A1") == "Control"
    assert q.experiment.label("B2") == "B2"          # empty name -> location
    assert timepoint_offsets_s(q.experiment)[-1] == 2 * 3600
    assert Project.from_dict({}).experiment.n_timepoints() == 49


def test_stamp():
    e = ExperimentSettings(well_names={"A1": "drug 1"})
    assert format_elapsed(3725) == "T+01:02"
    assert format_elapsed(90000) == "T+1d 01:00"
    assert stamp_lines(e, "A1", 60, None) == ["A1  drug 1", "T+00:01"]
    assert stamp_lines(e, "B3", 0, None)[0] == "B3"
    img = np.full((400, 400), 255, np.uint8)
    draw_stamp(img, ["A1", "T+00:01"], "bottom-right", 5)
    assert img[:200].min() == 255 and img[300:, 200:].min() < 200


class FakeStage:
    connected = True
    def __init__(self): self.moves = []
    def move_abs(self, x, y, wait=True): self.moves.append((x, y))
    def stream_busy(self): return False
    def is_busy(self): return False
    def stop(self): pass


def test_timelapse_emulated(tmp_path):
    pytest.importorskip("pypylon.pylon")
    from wellscan.core.timelapse import ExperimentLog
    from wellscan.hw.basler_camera import BaslerCamera
    from wellscan.hw.timelapse_run import TimeLapseRun
    devs = BaslerCamera.list_devices()
    if not devs:
        pytest.skip("no pylon emulator")
    cam = BaslerCamera()
    cam.open(devs[0][1])
    proj = Project()
    proj.optics.magnification = 4
    proj.optics.roi_w = proj.optics.roi_h = 0
    proj.scan.selected = ["A1", "B2"]
    proj.zaber.settle_ms = 0
    proj.stitch.refine = False
    e = proj.experiment
    e.interval_min, e.duration_h = 0.05, 0.1 / 60     # 3 s interval, 3 time points
    e.trigger, e.delete_tiles, e.save_stamped = "simulate", True, True
    e.video_well_px, e.video_plate_px = 128, 64
    e.well_names = {"A1": "ctrl"}
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    done = []
    run = TimeLapseRun(FakeStage(), None, cam, proj, pts, tmp_path / "exp", on_done=done.append)
    run.start()
    for _ in range(1200):
        if done:
            break
        time.sleep(0.05)
    cam.close()
    assert done and "finished: 3/3" in done[0], done
    tps = ExperimentLog(tmp_path / "exp").timepoints
    assert [t["index"] for t in tps] == [0, 1, 2]
    assert all(t["stitched"] and t["tiles_deleted"] and not t["error"] for t in tps)
    t0 = tmp_path / "exp" / "t0000"
    assert not list(t0.glob("0*_*.tif"))                     # raw tiles deleted
    assert (t0 / "stitched" / "A1.tif").exists() and (t0 / "stitched" / "stamped" / "A1.jpg").exists()
    vids = sorted(p.name for p in (tmp_path / "exp" / "videos").iterdir())
    assert any(v.startswith("A1_ctrl.") for v in vids) and any(v.startswith("B2.") for v in vids)
    assert any(v.startswith("plate.") for v in vids)
    import cv2
    v = next((tmp_path / "exp" / "videos").glob("plate.*"))
    cap = cv2.VideoCapture(str(v))
    assert int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) == 3
