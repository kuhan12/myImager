"""Orientation / pixel-size detection from the tiles of a run."""
import cv2
import numpy as np
import pytest

from wellscan.core.optics import OpticsDef
from wellscan.core.plate import PRESETS
from wellscan.core.project import Project
from wellscan.core.runfile import image_name, save_image, write_manifest
from wellscan.core.scan import ScanSettings, plan_scan
from wellscan.core.orient_detect import detect_orientation, is_clear_winner


def _run(tmp, rot, mirror, side, true_um=10.0, assumed_um=10.0, seed=3):
    rng = np.random.default_rng(seed)
    proj = Project()
    proj.plate = PRESETS["96-well (SBS)"]
    # sensor non-square so 90° errors also change the tile shape
    proj.optics = OpticsDef(sensor_px_x=360, sensor_px_y=280, pixel_um=assumed_um, magnification=1.0,
                            rot90=0, mirror=False, camera_side=side)
    proj.scan = ScanSettings(overlap_pct=20, margin_mm=0.2, selected=["A1"])
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    n = int(20.0 / (true_um / 1000))
    truth = cv2.resize(rng.random((n // 10, n // 10)).astype(np.float32), (n, n), interpolation=cv2.INTER_CUBIC)
    truth += 0.4 * cv2.GaussianBlur(rng.random((n, n)).astype(np.float32), (0, 0), 1.5)
    truth = cv2.normalize(truth, None, 10, 245, cv2.NORM_MINMAX).astype(np.uint8)
    true = OpticsDef(sensor_px_x=360, sensor_px_y=280, rot90=rot, mirror=mirror, camera_side=side)
    W, H = true.oriented_size_px()
    for p in pts:
        cx, cy = p.plate_x / (true_um / 1000), p.plate_y / (true_um / 1000)
        tile = truth[int(cy - H / 2):int(cy - H / 2) + H, int(cx - W / 2):int(cx - W / 2) + W]
        raw = tile[:, ::-1] if mirror != (side == "bottom") else tile     # undo orient(): flip, then rotate back
        raw = np.rot90(raw, -rot)
        save_image(tmp / image_name(p, "tif"), np.ascontiguousarray(raw))
    write_manifest(tmp, proj, pts)


@pytest.mark.parametrize("rot,mirror,side", [(0, False, "top"), (1, False, "top"), (2, True, "top"),
                                             (3, True, "top"), (1, False, "bottom"), (0, True, "bottom"),
                                             (3, False, "bottom")])
def test_detects_orientation(tmp_path, rot, mirror, side):
    _run(tmp_path, rot, mirror, side)
    res = detect_orientation(tmp_path, log=lambda s: None)
    assert (res[0].rot90, res[0].mirror) == (rot, mirror), [(o.label, round(o.score, 3)) for o in res[:3]]
    assert is_clear_winner(res)


def test_detects_wrong_magnification(tmp_path):
    _run(tmp_path, 1, False, "bottom", true_um=10.0, assumed_um=9.3)     # setting 7 % off
    res = detect_orientation(tmp_path, log=lambda s: None)
    assert (res[0].rot90, res[0].mirror) == (1, False)
    assert abs(res[0].um_per_px - 10.0) < 0.2, res[0].um_per_px


def test_run_async_callbacks_arrive_without_reference():
    import gc, os, time
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from wellscan.gui import widgets
    got = []
    def work(x):
        time.sleep(0.1)
        return x
    for i in range(3):
        widgets.run_async(work, i, on_done=lambda r: got.append(r))   # return value dropped on purpose
    gc.collect()
    t0 = time.time()
    while len(got) < 3 and time.time() - t0 < 5:
        app.processEvents()
        time.sleep(0.01)
    assert sorted(got) == [0, 1, 2] and not widgets._ACTIVE
