"""Core tests: geometry, calibration, scan planning and stitching (no hardware)."""
import math
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wellscan.core.calibration import StageCalibration, TaughtPoint
from wellscan.core.optics import OpticsDef
from wellscan.core.plate import PRESETS, parse_well_name, well_name, row_label
from wellscan.core.project import Project
from wellscan.core.runfile import image_name, save_image, write_manifest
from wellscan.core.scan import ScanSettings, plan_scan, tile_offsets, out_of_range
from wellscan.core.stitch import stitch_run


def test_well_names():
    assert well_name(0, 0) == "A1"
    assert well_name(7, 11) == "H12"
    assert well_name(15, 23) == "P24"
    assert row_label(26) == "AA" and row_label(31) == "AF"
    for r in range(32):
        for c in (0, 47):
            assert parse_well_name(well_name(r, c)) == (r, c)


def test_plate_presets():
    p96 = PRESETS["96-well (SBS)"]
    assert p96.well_center(7, 11) == pytest.approx((14.38 + 99, 11.24 + 63))
    p384 = PRESETS["384-well (SBS)"]
    assert p384.well_center(15, 23) == pytest.approx((12.13 + 23 * 4.5, 8.99 + 15 * 4.5))


def test_optics():
    o = OpticsDef(magnification=2.0)
    assert o.object_pixel_um() == pytest.approx(1.37)
    assert o.fov_mm()[0] == pytest.approx(4512 * 1.37e-3)
    o = OpticsDef(scale_mode="lens", focal_length_mm=50, object_distance_mm=100)
    assert o.effective_magnification() == pytest.approx(1.0)
    o = OpticsDef(scale_mode="measured", measured_um_per_px=5.0, roi_w=1000, roi_h=500, rot90=1)
    assert o.fov_mm() == pytest.approx((2.5, 5.0))


def test_tile_offsets_overlap():
    offs = tile_offsets(7.0, 2.0, 15.0)
    assert offs[0] == pytest.approx(-2.5) and offs[-1] == pytest.approx(2.5)
    step = offs[1] - offs[0]
    assert step <= 2.0 * 0.85 + 1e-9
    assert tile_offsets(1.0, 2.0, 15) == [0.0]


def test_calibration_affine_recovers_transform():
    plate = PRESETS["96-well (SBS)"]
    th = math.radians(0.7)
    A = 1.002 * np.array([[math.cos(th), -math.sin(th)], [math.sin(th), math.cos(th)]]) @ np.diag([-1, -1])
    b = np.array([120.0, 95.0])
    cal = StageCalibration()
    for w in ("A1", "A12", "H1"):
        r, c = parse_well_name(w)
        s = A @ np.array(plate.well_center(r, c)) + b
        cal.points.append(TaughtPoint(w, *s))
    A2, b2, rms = cal.solve(plate)
    assert np.allclose(A2, A, atol=1e-9) and np.allclose(b2, b, atol=1e-9) and rms < 1e-9
    # two points -> similarity also exact for a similarity transform
    cal.points = cal.points[:2]
    A3, b3, _ = cal.solve(plate)
    assert np.allclose(A3, A, atol=1e-9)
    # round trip
    pts = np.array([[20.0, 30.0]])
    assert np.allclose(cal.stage_to_plate(plate, cal.plate_to_stage(plate, pts)), pts)


def test_plan_scan_96_and_384():
    proj = Project()
    proj.optics.magnification = 4.0          # FOV ~3.09 mm -> 3x3 tiles per 96 well
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    per_well = len(pts) / 96
    assert 5 <= per_well <= 9
    assert len({p.well for p in pts}) == 96
    # serpentine: first row left->right, second row right->left
    assert pts[0].well == "A1"
    assert [p.well for p in pts if p.tile_row == 0 and p.tile_col == 1][:13][12] == "B12"
    proj.plate = PRESETS["384-well (SBS)"]
    proj.optics.magnification = 1.0          # FOV 12.3 mm covers several 384 wells
    proj.scan.mode = "area"
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    assert 0 < len(pts) < 384
    # every well centre is inside at least one tile
    fw, fh = proj.optics.fov_mm()
    for r, c in proj.plate.all_wells():
        x, y = proj.plate.well_center(r, c)
        assert any(abs(p.plate_x - x) <= fw / 2 and abs(p.plate_y - y) <= fh / 2 for p in pts)


def test_out_of_range():
    proj = Project()
    proj.calib.a1_stage_x, proj.calib.a1_stage_y = 50, 60  # plate extends far -> some points out
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    assert out_of_range(pts, proj.calib)


# ------------------------------------------------------------------ stitching
def _synthetic_run(tmp: Path, rot90: int, err_px: float, seed=1):
    """Render a textured plate region, cut tiles with stage errors, write a run."""
    rng = np.random.default_rng(seed)
    pix_um = 10.0
    proj = Project()
    proj.plate = PRESETS["96-well (SBS)"]
    proj.optics = OpticsDef(sensor_px_x=320, sensor_px_y=260, pixel_um=10.0, magnification=1.0, rot90=rot90)
    proj.scan = ScanSettings(overlap_pct=20, margin_mm=0.2, selected=["A1", "A2"])
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    # ground truth image of plate region x,y in [2, 34] mm
    x0 = y0 = 2.0
    n = int(32.0 / (pix_um / 1000))
    truth = rng.random((n // 8, n // 8)).astype(np.float32)
    truth = cv2.resize(truth, (n, n), interpolation=cv2.INTER_CUBIC)
    truth += 0.5 * cv2.GaussianBlur(rng.random((n, n)).astype(np.float32), (0, 0), 2)
    truth = cv2.normalize(truth, None, 10, 245, cv2.NORM_MINMAX).astype(np.uint8)
    W, H = proj.optics.oriented_size_px()
    for p in pts:
        ex, ey = rng.uniform(-err_px, err_px, 2)
        cx = (p.plate_x - x0) / (pix_um / 1000) + ex
        cy = (p.plate_y - y0) / (pix_um / 1000) + ey
        xa, ya = int(round(cx - W / 2)), int(round(cy - H / 2))
        tile = truth[ya:ya + H, xa:xa + W]
        raw = np.rot90(tile, -rot90)    # what the (rotated) camera would deliver
        save_image(tmp / image_name(p, "tif"), np.ascontiguousarray(raw))
    write_manifest(tmp, proj, pts)
    return proj, truth, x0, y0, pix_um


def _err_vs_truth(img, proj, truth, x0, y0, pix_um, well="A1"):
    r, c = parse_well_name(well)
    cx, cy = proj.plate.well_center(r, c)
    cover = proj.plate.well_size + 2 * proj.scan.margin_mm
    ox = int(round((cx - cover / 2 - x0) / (pix_um / 1000)))
    oy = int(round((cy - cover / 2 - y0) / (pix_um / 1000)))
    ref = truth[oy:oy + img.shape[0], ox:ox + img.shape[1]].astype(np.float32)
    inner = (slice(60, -60), slice(60, -60))
    m = img[inner] > 0
    return float(np.mean(np.abs(img[inner].astype(np.float32)[m] - ref[inner][m])))


@pytest.mark.parametrize("rot90", [0, 1])
def test_stitch_refinement(tmp_path, rot90):
    proj, truth, x0, y0, pix_um = _synthetic_run(tmp_path, rot90, err_px=6)
    proj.stitch.mask_round = False
    proj.stitch.refine = False
    out = stitch_run(tmp_path, tmp_path / "nominal", proj.stitch, log=lambda s: None)
    assert [p.name for p in out] == ["A1.tif", "A2.tif"]
    import tifffile
    e_nom = _err_vs_truth(tifffile.imread(out[0]), proj, truth, x0, y0, pix_um)
    proj.stitch.refine = True
    out = stitch_run(tmp_path, tmp_path / "refined", proj.stitch, log=lambda s: None)
    e_ref = _err_vs_truth(tifffile.imread(out[0]), proj, truth, x0, y0, pix_um)
    print(f"rot90={rot90}: mean abs error nominal={e_nom:.2f}, refined={e_ref:.2f}")
    assert e_ref < e_nom * 0.6
    assert (tmp_path / "refined" / "overview.png").exists()


def test_stitch_exact_positions(tmp_path):
    proj, truth, x0, y0, pix_um = _synthetic_run(tmp_path, 0, err_px=0)
    proj.stitch.mask_round = False
    out = stitch_run(tmp_path, None, proj.stitch, log=lambda s: None)
    import tifffile
    e = _err_vs_truth(tifffile.imread(out[1]), proj, truth, x0, y0, pix_um, well="A2")
    assert e < 2.0


def test_camera_side_orientation():
    import numpy as np
    from wellscan.core.optics import OpticsDef
    img = np.arange(6).reshape(2, 3)
    assert (OpticsDef().orient(img) == img).all()
    assert (OpticsDef(camera_side="bottom").orient(img) == img[:, ::-1]).all()
    # mounting mirror and bottom view cancel out
    assert (OpticsDef(camera_side="bottom", mirror=True).orient(img) == img).all()
    # old projects without the field load as "top"
    assert OpticsDef.from_dict({"rot90": 1}).camera_side == "top"


def test_well_orders():
    from wellscan.core.plate import PlateDef, well_name
    from wellscan.core.scan import ScanSettings, order_wells, plan_scan
    from wellscan.core.optics import OpticsDef
    p = PlateDef()
    names = lambda s: [well_name(*w) for w in order_wells(p, p.all_wells(), s)]
    b = names(ScanSettings(well_order="blocks", block_cols=4, block_rows=2))
    assert b[:12] == ["A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4", "A5", "A6", "A7", "A8"]
    assert b[24:28] == ["C1", "C2", "C3", "C4"] and len(b) == 96
    b = names(ScanSettings(well_order="blocks", block_cols=4, block_rows=2, block_order="cols",
                           in_block_order="cols_serpentine"))
    assert b[:10] == ["A1", "B1", "B2", "A2", "A3", "B3", "B4", "A4", "C1", "D1"]
    c = names(ScanSettings(well_order="custom", custom_order="A4-A1, H1-G1, C3-D4"))
    assert c[:10] == ["A4", "A3", "A2", "A1", "H1", "G1", "C3", "C4", "D3", "D4"]
    assert len(c) == 96 and c[10] == "A5"
    with pytest.raises(ValueError):
        names(ScanSettings(well_order="custom", custom_order="A1-Z99"))
    s = ScanSettings(selected=["A1"], tile_order="rows")
    pts = plan_scan(p, OpticsDef(magnification=10), s)
    rows = [(q.tile_row, q.tile_col) for q in pts]
    assert rows == sorted(rows)            # raster: no serpentine reversal


def test_compare_scan_orders():
    from wellscan.core.estimate import compare_scan_orders
    p = Project()
    p.optics.magnification = 5
    rows = compare_scan_orders(p)
    assert len(rows) == 16
    assert rows == sorted(rows, key=lambda r: r["seconds"])
    best = (rows[0]["well_order"], rows[0]["tile_order"])
    assert best[0].endswith("serpentine") and best[1].endswith("serpentine")
    worst = rows[-1]
    assert worst["seconds"] > rows[0]["seconds"] and worst["path_mm"] > rows[0]["path_mm"]
    assert all(abs(r["fixed_s"] - rows[0]["fixed_s"]) < 1e-6 for r in rows)
