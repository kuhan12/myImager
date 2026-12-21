"""Scan planning: which plate points to image and in which order."""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict, field
from typing import List, Optional, Tuple

import numpy as np

from .calibration import StageCalibration
from .optics import OpticsDef
from .plate import PlateDef, well_name


@dataclass
class ScanSettings:
    # "per_well": a tile grid centred on every selected well
    # "area"    : one tile grid over the bounding box of all selected wells
    #             (best when one field of view covers several wells)
    mode: str = "per_well"
    overlap_pct: float = 15.0          # minimum overlap between neighbour tiles
    margin_mm: float = 0.2             # extra border imaged around each well
    well_order: str = "rows_serpentine"  # rows_serpentine | rows | cols_serpentine | cols
    skip_outside_tiles: bool = True    # drop tiles that miss a round well entirely
    selected: List[str] = field(default_factory=list)  # empty -> all wells

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "ScanSettings":
        known = {k: d[k] for k in ScanSettings.__dataclass_fields__ if k in d}
        return ScanSettings(**known)


@dataclass
class ScanPoint:
    index: int
    well: str              # well name, or "" in area mode
    tile_row: int
    tile_col: int
    plate_x: float         # image centre in plate coordinates (mm)
    plate_y: float
    stage_x: float = 0.0   # stage position (mm)
    stage_y: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def tile_offsets(extent: float, fov: float, overlap_pct: float) -> List[float]:
    """Centre offsets (relative to region centre) covering `extent` with tiles of `fov`."""
    if extent <= fov:
        return [0.0]
    step_max = fov * (1.0 - overlap_pct / 100.0)
    if step_max <= 0:
        raise ValueError("Overlap must be < 100 %")
    n = math.ceil((extent - fov) / step_max) + 1
    step = (extent - fov) / (n - 1)
    start = -(extent - fov) / 2.0
    return [start + i * step for i in range(n)]


def _order_wells(plate: PlateDef, wells: List[Tuple[int, int]], order: str) -> List[Tuple[int, int]]:
    wells = sorted(set(wells))
    if order.startswith("rows"):
        groups = {}
        for r, c in wells:
            groups.setdefault(r, []).append((r, c))
        out = []
        for i, r in enumerate(sorted(groups)):
            g = sorted(groups[r], key=lambda w: w[1])
            if order == "rows_serpentine" and i % 2:
                g.reverse()
            out += g
        return out
    groups = {}
    for r, c in wells:
        groups.setdefault(c, []).append((r, c))
    out = []
    for i, c in enumerate(sorted(groups)):
        g = sorted(groups[c], key=lambda w: w[0])
        if order == "cols_serpentine" and i % 2:
            g.reverse()
        out += g
    return out


def _serpentine_grid(xs: List[float], ys: List[float]):
    """Yield (tile_row, tile_col, dx, dy) in serpentine order."""
    for ri, dy in enumerate(ys):
        cols = list(enumerate(xs))
        if ri % 2:
            cols.reverse()
        for ci, dx in cols:
            yield ri, ci, dx, dy


def _tile_hits_well(plate: PlateDef, cx: float, cy: float, tx: float, ty: float,
                    fw: float, fh: float) -> bool:
    """Does a tile centred at (tx, ty) overlap the well centred at (cx, cy)?"""
    h = plate.well_size / 2.0
    if plate.well_shape != "round":
        return abs(tx - cx) < h + fw / 2 and abs(ty - cy) < h + fh / 2
    # closest point of the tile rectangle to the well centre
    qx = min(max(cx, tx - fw / 2), tx + fw / 2)
    qy = min(max(cy, ty - fh / 2), ty + fh / 2)
    return (qx - cx) ** 2 + (qy - cy) ** 2 < h * h


def selected_wells(plate: PlateDef, scan: ScanSettings) -> List[Tuple[int, int]]:
    if not scan.selected:
        return plate.all_wells()
    from .plate import parse_well_name
    out = []
    for name in scan.selected:
        try:
            r, c = parse_well_name(name)
        except ValueError:
            continue
        if 0 <= r < plate.rows and 0 <= c < plate.cols:
            out.append((r, c))
    return out


def plan_scan(plate: PlateDef, optics: OpticsDef, scan: ScanSettings,
              calib: Optional[StageCalibration] = None) -> List[ScanPoint]:
    fw, fh = optics.fov_mm()
    wells = _order_wells(plate, selected_wells(plate, scan), scan.well_order)
    pts: List[ScanPoint] = []
    cover = plate.well_size + 2 * scan.margin_mm

    if scan.mode == "per_well":
        xs = tile_offsets(cover, fw, scan.overlap_pct)
        ys = tile_offsets(cover, fh, scan.overlap_pct)
        for (r, c) in wells:
            cx, cy = plate.well_center(r, c)
            for tr, tc, dx, dy in _serpentine_grid(xs, ys):
                tx, ty = cx + dx, cy + dy
                if scan.skip_outside_tiles and not _tile_hits_well(plate, cx, cy, tx, ty, fw, fh):
                    continue
                pts.append(ScanPoint(len(pts), well_name(r, c), tr, tc, tx, ty))
    else:  # area
        if not wells:
            return []
        centers = np.array([plate.well_center(r, c) for r, c in wells])
        x0, y0 = centers.min(axis=0) - cover / 2
        x1, y1 = centers.max(axis=0) + cover / 2
        mx, my = (x0 + x1) / 2, (y0 + y1) / 2
        xs = tile_offsets(x1 - x0, fw, scan.overlap_pct)
        ys = tile_offsets(y1 - y0, fh, scan.overlap_pct)
        for tr, tc, dx, dy in _serpentine_grid(xs, ys):
            tx, ty = mx + dx, my + dy
            if scan.skip_outside_tiles and not any(
                    _tile_hits_well(plate, *plate.well_center(r, c), tx, ty, fw, fh)
                    for r, c in wells):
                continue
            pts.append(ScanPoint(len(pts), "", tr, tc, tx, ty))

    if calib is not None and pts:
        st = calib.plate_to_stage(plate, np.array([(p.plate_x, p.plate_y) for p in pts]))
        for p, (sx, sy) in zip(pts, st):
            p.stage_x, p.stage_y = float(sx), float(sy)
    return pts


@dataclass
class Frame:
    """One camera trigger: a scan point imaged through one channel."""
    index: int             # global trigger order
    point: int             # ScanPoint.index
    channel: int           # index into the active channel list
    channel_name: str = ""
    filter_index: int = 1

    def to_dict(self) -> dict:
        return asdict(self)


def build_frames(points: List[ScanPoint], wheel) -> List[Frame]:
    """Order of camera triggers for the chosen filter-wheel mode."""
    chans = wheel.active_channels()
    frames: List[Frame] = []

    def add(p, ci):
        c = chans[ci]
        frames.append(Frame(len(frames), p.index, ci, c.name if wheel.mode != "none" else "", c.filter_index))

    if wheel.mode == "per_pass":
        for ci in range(len(chans)):
            for p in points:
                add(p, ci)
    elif wheel.mode == "per_position":
        order = list(range(len(chans)))
        for k, p in enumerate(points):
            seq = order[::-1] if (wheel.channel_order == "serpentine" and k % 2) else order
            for ci in seq:
                add(p, ci)
    else:
        for p in points:
            add(p, 0)
    return frames


def channel_pattern(wheel) -> List[int]:
    """Channel order of one repeating period of frames (for the camera sequencer)."""
    n = len(wheel.active_channels())
    if wheel.mode != "per_position" or n <= 1:
        return [0]
    base = list(range(n))
    return base + base[::-1] if wheel.channel_order == "serpentine" else base


def out_of_range(points: List[ScanPoint], calib: StageCalibration) -> List[ScanPoint]:
    return [p for p in points
            if not (calib.x_min <= p.stage_x <= calib.x_max and calib.y_min <= p.stage_y <= calib.y_max)]


def path_length_mm(points: List[ScanPoint]) -> float:
    if len(points) < 2:
        return 0.0
    a = np.array([(p.stage_x, p.stage_y) for p in points])
    # streams use coordinated (line) moves -> euclidean distance
    return float(np.sum(np.linalg.norm(np.diff(a, axis=0), axis=1)))


def estimate_time_s(points: List[ScanPoint], speed_mm_s: float, accel_mm_s2: float,
                    settle_ms: float, per_image_ms: float) -> float:
    """Rough cycle time: trapezoidal moves + settle + exposure/handshake per point."""
    t = 0.0
    for a, b in zip(points, points[1:]):
        d = math.hypot(b.stage_x - a.stage_x, b.stage_y - a.stage_y)
        d_acc = speed_mm_s ** 2 / accel_mm_s2
        if d < d_acc:
            t += 2 * math.sqrt(d / accel_mm_s2)
        else:
            t += 2 * speed_mm_s / accel_mm_s2 + (d - d_acc) / speed_mm_s
    return t + len(points) * (settle_ms + per_image_ms) / 1000.0
