"""Multi-channel: frame ordering, channel-aligned stitching, sequencer setup, multi-pass run."""
import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("PYLON_CAMEMU", "1")

from wellscan.core.project import Channel, Project
from wellscan.core.runfile import image_name, read_manifest, manifest_frames, save_image, write_manifest
from wellscan.core.scan import build_frames, channel_pattern, plan_scan
from wellscan.core.stitch import stitch_run
from test_core import _synthetic_run


def _wheel(proj, mode, n=3, order="serpentine"):
    proj.wheel.mode = mode
    proj.wheel.channel_order = order
    proj.wheel.channels = [Channel(f"F{i + 1}", i + 1, 1000.0 * (i + 1)) for i in range(n)]
    return proj


def test_build_frames_orders():
    proj = Project()
    proj.optics.magnification = 4
    proj.scan.selected = ["A1"]
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    assert [f.channel for f in build_frames(pts, proj.wheel)] == [0] * len(pts)
    _wheel(proj, "per_pass", 2)
    fr = build_frames(pts, proj.wheel)
    assert [f.channel for f in fr] == [0] * len(pts) + [1] * len(pts)
    assert [f.point for f in fr[:len(pts)]] == [p.index for p in pts]
    _wheel(proj, "per_position", 3)
    fr = build_frames(pts, proj.wheel)
    assert [f.channel for f in fr[:6]] == [0, 1, 2, 2, 1, 0]
    assert channel_pattern(proj.wheel) == [0, 1, 2, 2, 1, 0]
    # the sequencer pattern repeats exactly with the frame order
    pat = channel_pattern(proj.wheel)
    assert all(f.channel == pat[i % len(pat)] for i, f in enumerate(fr))
    proj.wheel.channels[1].enabled = False
    assert [c.name for c in proj.wheel.active_channels()] == ["F1", "F3"]
    proj.wheel.channel_order = "cyclic"
    assert channel_pattern(proj.wheel) == [0, 1]


def test_multichannel_stitch_aligned(tmp_path):
    """Channel 2 = inverted image of channel 1 (written for the same frames' positions).
    Registration from channel 1 must keep channel 2 aligned: ch1 + ch2 == 255 everywhere."""
    proj, truth, x0, y0, pix_um = _synthetic_run(tmp_path, 0, err_px=6)
    project, points, _ = read_manifest(tmp_path)
    _wheel(project, "per_position", 2, "cyclic")
    frames = build_frames(points, project.wheel)
    # re-write the single-channel tiles as a 2-channel run
    from wellscan.core.runfile import find_image, load_image
    tiles = {p.index: load_image(find_image(tmp_path, p.index)) for p in points}
    for f in tmp_path.glob("0*_*.tif"):
        f.unlink()
    by = {p.index: p for p in points}
    for f in frames:
        img = tiles[f.point] if f.channel == 0 else 255 - tiles[f.point]
        save_image(tmp_path / image_name(by[f.point], "tif", f), img)
    write_manifest(tmp_path, project, points, frames=frames)
    project.stitch.mask_round = False
    out = stitch_run(tmp_path, None, project.stitch, log=lambda s: None)
    names = sorted(str(p.relative_to(tmp_path / "stitched")) for p in out)
    assert names == ["F1/A1.tif", "F1/A2.tif", "F2/A1.tif", "F2/A2.tif"]
    import tifffile
    a = tifffile.imread(tmp_path / "stitched/F1/A1.tif").astype(int)
    b = tifffile.imread(tmp_path / "stitched/F2/A1.tif").astype(int)
    inner = (slice(40, -40), slice(40, -40))
    assert np.abs(a[inner] + b[inner] - 255).mean() < 1.0
    stack = tifffile.imread(tmp_path / "stitched/A1_channels.tif")
    assert stack.shape[0] == 2
    assert (tmp_path / "stitched/F2/overview.png").exists()


def test_channel_offset_applied(tmp_path):
    proj, truth, *_ = _synthetic_run(tmp_path, 0, err_px=0)
    project, points, _ = read_manifest(tmp_path)
    _wheel(project, "per_position", 2, "cyclic")
    project.wheel.channels[1].offset_x_px = 10
    frames = build_frames(points, project.wheel)
    from wellscan.core.runfile import find_image, load_image
    tiles = {p.index: load_image(find_image(tmp_path, p.index)) for p in points}
    for f in tmp_path.glob("0*_*.tif"):
        f.unlink()
    by = {p.index: p for p in points}
    for f in frames:
        save_image(tmp_path / image_name(by[f.point], "tif", f), tiles[f.point])
    write_manifest(tmp_path, project, points, frames=frames)
    project.stitch.mask_round = False
    project.stitch.refine = False
    stitch_run(tmp_path, None, project.stitch, wells=["A1"], log=lambda s: None)
    import tifffile
    a = tifffile.imread(tmp_path / "stitched/F1/A1.tif").astype(int)
    b = tifffile.imread(tmp_path / "stitched/F2/A1.tif").astype(int)
    assert np.abs(b[100:-100, 110:-90] - a[100:-100, 100:-100]).mean() < 1.0


def test_old_manifest_without_frames(tmp_path):
    _synthetic_run(tmp_path, 0, err_px=0)
    project, points, doc = read_manifest(tmp_path)
    assert "frames" not in doc   # written like a pre-multichannel run
    fr = manifest_frames(doc, points)
    assert [f.point for f in fr] == [p.index for p in points] and not any(f.channel_name for f in fr)
    out = stitch_run(tmp_path, None, project.stitch, log=lambda s: None)
    assert sorted(p.name for p in out) == ["A1.tif", "A2.tif"]       # no channel folders


# ------------------------------------------------------------------ camera
def test_sequencer_programming():
    from wellscan.hw.basler_camera import BaslerCamera
    calls = []

    class FakeCam(BaslerCamera):
        def _node(self, name): return object()
        def stop(self): pass
        def symbolics(self, name): return ["FrameStart", "ExposureActive"]
        def set(self, name, value, warn=None):
            calls.append((name, value)); return True
        def _execute(self, name, warn):
            calls.append((name, "exec")); return True

    cam = FakeCam()
    assert cam.configure_sequencer([(1000, 0), (2000, 1.5), (5000, 3)]) == []
    sets = [i for i, c in enumerate(calls) if c[0] == "SequencerSetSelector"]
    assert [calls[i][1] for i in sets] == [0, 1, 2]
    assert ("ExposureTime", 2000.0) in calls and ("Gain", 3.0) in calls
    nxt = [v for n, v in calls if n == "SequencerSetNext"]
    assert nxt == [1, 2, 0]
    assert ("SequencerTriggerSource", "ExposureActive") in calls
    assert calls.count(("SequencerSetSave", "exec")) == 3
    assert calls[-1] == ("SequencerMode", "On")


class FakeStage:
    connected = True
    def __init__(self): self.moves = []
    def move_abs(self, x, y, wait=True): self.moves.append((x, y))
    def stream_busy(self): return False
    def is_busy(self): return False
    def stop(self): pass


class FakeWheel:
    def __init__(self): self.positions = []
    def move_to(self, i): self.positions.append(i)


def test_multipass_emulated(tmp_path):
    pytest.importorskip("pypylon.pylon")
    from wellscan.hw.basler_camera import BaslerCamera
    from wellscan.hw.multipass import MultiPassRun
    devs = BaslerCamera.list_devices()
    if not devs:
        pytest.skip("no pylon emulator")
    cam = BaslerCamera()
    cam.open(devs[0][1])
    proj = Project()
    proj.optics.magnification = 4
    proj.scan.selected = ["A1"]
    proj.zaber.settle_ms = 0
    proj.wheel.settle_ms = 0
    _wheel(proj, "per_pass", 2)
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    stage, wheel, done, status = FakeStage(), FakeWheel(), [], []
    exposures = []
    orig = cam.set_exposure_gain
    cam.set_exposure_gain = lambda e, g: (exposures.append(e), orig(e, g))
    run = MultiPassRun(stage, wheel, cam, proj, pts, tmp_path, on_done=lambda s, n: done.append((s, n)),
                       on_status=status.append, simulate_mcu=True)
    run.start()
    for _ in range(300):
        if done:
            break
        time.sleep(0.05)
    cam.close()
    assert run.error is None, run.error
    assert done == [(2 * len(pts), 2 * len(pts))]
    assert wheel.positions == [1, 2]
    assert exposures[-2:] == [1000.0, 2000.0]
    assert len(stage.moves) == 2 * len(pts)
    files = sorted(p.name for p in tmp_path.glob("0*_*"))
    assert len(files) == 2 * len(pts)
    assert files[0].endswith("_F1.tif") and files[-1].endswith("_F2.tif")


class FakeFocus:
    connected = True
    def __init__(self): self.moves = []
    def go_focus(self, off=0.0, z=None): self.moves.append(off); self.z.append(z)
    @property
    def z(self):
        return self.__dict__.setdefault("_z", [])


def test_multipass_moves_focus_per_channel(tmp_path):
    pytest.importorskip("pypylon.pylon")
    from wellscan.hw.basler_camera import BaslerCamera
    from wellscan.hw.multipass import MultiPassRun
    devs = BaslerCamera.list_devices()
    if not devs:
        pytest.skip("no pylon emulator")
    cam = BaslerCamera()
    cam.open(devs[0][1])
    proj = Project()
    proj.optics.magnification = 4
    proj.scan.selected = ["A1"]
    proj.zaber.settle_ms = proj.wheel.settle_ms = 0
    _wheel(proj, "per_pass", 2)
    proj.wheel.channels[1].z_offset_um = 12.5
    proj.focus.enabled = True
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    focus, done = FakeFocus(), []
    run = MultiPassRun(FakeStage(), FakeWheel(), cam, proj, pts, tmp_path, on_done=lambda s, n: done.append(s),
                       simulate_mcu=True, focus=focus)
    run.start()
    for _ in range(300):
        if done:
            break
        time.sleep(0.05)
    cam.close()
    assert run.error is None, run.error
    assert focus.moves == [0.0, 12.5]
    assert focus.z == [proj.focus.focus_mm] * 2


def test_simulated_run_uses_focus_map_per_well(tmp_path):
    pytest.importorskip("pypylon.pylon")
    from wellscan.core.autofocus import FocusMap, FocusPoint
    from wellscan.hw.basler_camera import BaslerCamera
    from wellscan.hw.multipass import MultiPassRun
    devs = BaslerCamera.list_devices()
    if not devs:
        pytest.skip("no pylon emulator")
    cam = BaslerCamera()
    cam.open(devs[0][1])
    proj = Project()
    proj.optics.magnification = 4
    proj.scan.selected = ["A1", "A12"]
    proj.zaber.settle_ms = 0
    proj.focus.enabled, proj.focus.use_map = True, True
    pts3 = [FocusPoint("A1", 14.38, 11.24, 5.0), FocusPoint("A12", 113.38, 11.24, 5.099),
            FocusPoint("H1", 14.38, 74.24, 5.0)]
    proj.focus.focus_map = FocusMap(pts3).fit().to_list()
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    focus, done = FakeFocus(), []
    run = MultiPassRun(FakeStage(), None, cam, proj, pts, tmp_path, on_done=lambda s, n: done.append(s),
                       simulate_mcu=True, focus=focus)
    run.start()
    for _ in range(300):
        if done:
            break
        time.sleep(0.05)
    cam.close()
    assert run.error is None, run.error
    # first the scan-centre Z, then one move per well: A1 = 5.000, A12 = 5.099
    assert [round(z, 4) for z in focus.z[1:]] == [5.0, 5.099]


def test_pick_device_and_port_clash():
    from types import SimpleNamespace as NS
    from wellscan.hw.filter_wheel import pick_device
    from wellscan.gui.tab_stage import port_clash
    d1 = NS(device_address=1)
    assert pick_device([d1], 2, "COM5", "wheel") is d1          # single device on its own port
    with pytest.raises(RuntimeError):
        pick_device([d1, NS(device_address=3)], 2, "COM5", "wheel")
    p = Project()
    p.zaber.port, p.focus.enabled, p.focus.port = "COM3", True, "com3"
    assert "Z stage" in port_clash(p, "z")
    p.focus.port = "COM4"
    p.wheel.mode, p.wheel.use_stage_connection, p.wheel.port = "per_pass", False, "COM5"
    assert port_clash(p, "z") == "" and port_clash(p, "wheel") == ""
