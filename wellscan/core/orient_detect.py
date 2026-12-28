"""Find the camera orientation (rotation / mirror) and the real pixel size from a scan.

For each of the 8 possible orientations the tiles of one well are placed at their nominal stage
positions and every overlapping neighbour pair is phase-correlated. With the right orientation the
overlaps show the same content (high correlation peak, small correction); with a wrong one they don't.
The winner's corrections also give the true µm/pixel (if the magnification setting is off, all
neighbours are off by the same factor).
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np

from .plate import parse_well_name, well_name
from .runfile import find_image, load_image, manifest_frames, read_manifest
from .scan import selected_wells
from .stitch import Tile, measure_pair, prepare_tile, well_tiles


@dataclass
class OrientResult:
    rot90: int                 # setting for "Image rotation" (0..3, x 90° CCW)
    mirror: bool               # setting for "Mirror horizontally" (with the run's camera position)
    score: float
    pairs: int
    median_shift_px: float     # remaining correction at full resolution
    um_per_px: float           # measured pixel size at the sample (0 = not measurable)

    @property
    def label(self) -> str:
        return f"{self.rot90 * 90}° CCW, mirror {'on' if self.mirror else 'off'}"


def _pick_well(project, points) -> Optional[str]:
    """The selected well with the most tiles (ties: first in scan order)."""
    best, n_best = None, 1
    for r, c in selected_wells(project.plate, project.scan):
        n = len(well_tiles(project, points, r, c))
        if n > n_best:
            best, n_best = well_name(r, c), n
    return best


def detect_orientation(run_dir: str | Path, well: Optional[str] = None, max_tiles: int = 25,
                       work_px: int = 700, log: Callable[[str], None] = print) -> List[OrientResult]:
    """Results for all 8 orientations, best first."""
    run_dir = Path(run_dir)
    project, points, doc = read_manifest(run_dir)
    frames = manifest_frames(doc, points)
    well = (well or _pick_well(project, points) or "").upper()
    if not well:
        raise ValueError("Orientation needs a well with at least 2 overlapping tiles")
    r, c = parse_well_name(well)
    wpts = well_tiles(project, points, r, c)
    ref_ch = min(f.channel for f in frames)
    fmap = {f.point: f.index for f in frames if f.channel == ref_ch}
    raws = {}
    for p in wpts:
        path = find_image(run_dir, fmap.get(p.index, -1)) if p.index in fmap else None
        if path is not None:
            raws[p.index] = load_image(path)
    wpts = [p for p in wpts if p.index in raws]
    if len(wpts) < 2:
        raise ValueError(f"{well}: fewer than 2 tiles found in {run_dir} (were the tiles deleted?)")
    if len(wpts) > max_tiles:          # keep a compact block around the well centre
        cx, cy = project.plate.well_center(r, c)
        wpts = sorted(wpts, key=lambda p: (p.plate_x - cx) ** 2 + (p.plate_y - cy) ** 2)[:max_tiles]
    h0, w0 = next(iter(raws.values())).shape[:2]
    scale = min(1.0, work_px / max(h0, w0))
    base_um = project.optics.object_pixel_um()
    pix_mm = base_um / 1000.0 / scale
    log(f"Testing 8 orientations on {well}: {len(wpts)} tiles, {base_um:.3f} µm/px assumed")

    results: List[OrientResult] = []
    for rot in range(4):
        for flip in (False, True):
            pr = copy.deepcopy(project)
            pr.optics.rot90 = rot
            pr.optics.mirror = flip
            pr.optics.fine_angle_deg = 0.0
            tiles = []
            for p in wpts:
                img, wt = prepare_tile(raws[p.index], pr, scale, "none")
                th, tw = img.shape[:2]
                tiles.append(Tile(p, img, wt, p.plate_x / pix_mm - tw / 2, p.plate_y / pix_mm - th / 2))
            tw, th = tiles[0].img.shape[1], tiles[0].img.shape[0]
            tol = 0.15 * max(tw, th)
            score, n, shifts, ratios = 0.0, 0, [], []
            for i in range(len(tiles)):
                for j in range(i + 1, len(tiles)):
                    a, b = tiles[i], tiles[j]
                    nx, ny = b.x - a.x, b.y - a.y
                    if abs(nx) > tw * 0.98 and abs(ny) > th * 0.98:
                        continue
                    m = measure_pair(a, b, min_overlap=16)
                    if m is None:
                        continue
                    dx, dy, resp = m
                    d = math.hypot(dx, dy)
                    score += resp * math.exp(-(d / tol) ** 2)
                    n += 1
                    shifts.append(d / scale)
                    nom = math.hypot(nx, ny)
                    if resp > 0.1 and nom > 1:
                        ratios.append(nom / max(math.hypot(nx + dx, ny + dy), 1e-6))
            um = float(base_um * np.median(ratios)) if len(ratios) >= 2 else 0.0
            # candidates keep the run's camera position, so `flip` is directly the user's mirror setting
            results.append(OrientResult(rot, flip, score / max(n, 1), n,
                                        float(np.median(shifts)) if shifts else 0.0, um))
    results.sort(key=lambda o: o.score, reverse=True)
    for o in results:
        log(f"  {o.label:<26} score {o.score:.3f}  ({o.pairs} pairs, median correction "
            f"{o.median_shift_px:.0f} px)")
    return results


def is_clear_winner(results: List[OrientResult]) -> bool:
    return len(results) > 1 and results[0].pairs > 0 and results[0].score > 1.5 * max(results[1].score, 1e-3)
