"""Camera + acquisition test against the Basler pylon camera emulator (no hardware)."""
import os, sys, time
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("PYLON_CAMEMU", "1")

pylon = pytest.importorskip("pypylon.pylon")

from wellscan.core.project import Project
from wellscan.core.scan import plan_scan
from wellscan.core.runfile import read_manifest, find_image, load_image
from wellscan.hw.basler_camera import BaslerCamera
from wellscan.hw.acquisition import AcquisitionRun


def test_emulated_acquisition(tmp_path):
    devs = BaslerCamera.list_devices()
    if not devs:
        pytest.skip("no pylon devices (emulator disabled)")
    cam = BaslerCamera()
    cam.open(devs[0][1])
    proj = Project()
    proj.optics.magnification = 4.0
    proj.scan.selected = ["A1", "B2"]
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    proj.camera.exposure_us = 2000
    warns = cam.apply(proj.camera)
    print("warnings:", warns)
    assert cam.get("TriggerMode") == "On"
    assert cam.get("TriggerSource") == "Line1"
    img = cam.grab_one()
    assert img.ndim == 2 and img.size > 0
    done = []
    run = AcquisitionRun(cam, proj, pts, tmp_path, on_done=lambda s, n: done.append((s, n)))
    run.start(software_trigger=True)
    for _ in pts:
        cam.software_trigger()
        time.sleep(0.02)
    for _ in range(200):
        if done:
            break
        time.sleep(0.05)
    h, w = cam.get("Height"), cam.get("Width")
    cam.close()
    assert done and done[0] == (len(pts), len(pts))
    _, points, _ = read_manifest(tmp_path)
    assert len(points) == len(pts)
    assert load_image(find_image(tmp_path, len(pts) - 1)).shape == (h, w)
