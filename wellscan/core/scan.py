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
    # well visiting order: rows_serpentine | rows | cols_serpentine | cols | blocks | custom
    well_order: str = "rows_serpentine"
    block_cols: int = 4                # "blocks": block size in wells (columns x rows)
    block_rows: int = 2
    block_order: str = "rows"          # order of the blocks on the plate (same choices as LINE_ORDERS)
    in_block_order: str = "rows"       # order of the wells inside a block
    custom_order: str = ""             # "custom": e.g. "A1-A4, B1-B4, A5-A8, B5-B8"; unlisted wells follow
    tile_order: str = "rows_serpentine"  # tiles inside a well / area grid (LINE_ORDERS)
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


LINE_ORDERS = ("rows_serpentine", "rows", "cols_serpentine", "cols")


def _line_order(cells: List[Tuple[int, int]], order: str) -> List[Tuple[int, int]]:
    """Order (row, col) cells line by line: rows (Z) or columns (N), optionally serpentine."""
    by_cols = order.startswith("cols")
    groups = {}
    for r, c in set(cells):
        groups.setdefault(c if by_cols else r, []).append((r, c))
    out = []
    for i, k in enumerate(sorted(groups)):
        g = sorted(groups[k], key=lambda w: w[0] if by_cols else w[1])
        if order.endswith("serpentine") and i % 2:
            g.reverse()
        out += g
    return out


def parse_well_list(text: str, plate: PlateDef) -> List[Tuple[int, int]]:
    """'A1-A4, B1, A5-H5, C3-D6' -> wells in the written order. A range along one row or one column
    is walked from its first to its last well (so 'A4-A1' runs backwards); any other range is a
    rectangle, walked row by row."""
    from .plate import parse_well_name
    out: List[Tuple[int, int]] = []
    for part in text.replace(";", ",").replace("\n", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                a, b = (parse_well_name(x) for x in part.split("-", 1))
            else:
                a = b = parse_well_name(part)
        except (ValueError, IndexError):
            raise ValueError(f"Custom well order: cannot read '{part}'")
        for r, c in (a, b):
            if not (0 <= r < plate.rows and 0 <= c < plate.cols):
                raise ValueError(f"Custom well order: '{part}' is outside the {plate.rows}x{plate.cols} plate")
        (r0, c0), (r1, c1) = a, b
        if r0 == r1 or c0 == c1:
            n = max(abs(r1 - r0), abs(c1 - c0))
            sr, sc = (r1 > r0) - (r1 < r0), (c1 > c0) - (c1 < c0)
            out += [(r0 + i * sr, c0 + i * sc) for i in range(n + 1)]
        else:
            out += [(r, c) for r in range(min(r0, r1), max(r0, r1) + 1)
                    for c in range(min(c0, c1), max(c0, c1) + 1)]
    return out


def order_wells(plate: PlateDef, wells: List[Tuple[int, int]], scan: "ScanSettings") -> List[Tuple[int, int]]:
    wells = sorted(set(wells))
    order = scan.well_order
    if order in LINE_ORDERS:
        return _line_order(wells, order)
    if order == "blocks":
        bw, bh = max(1, scan.block_cols), max(1, scan.block_rows)
        blocks = {}
        for r, c in wells:
            blocks.setdefault((r // bh, c // bw), []).append((r, c))
        out = []
        for key in _line_order(list(blocks), scan.block_order):
            out += _line_order(blocks[key], scan.in_block_order)
        return out
    if order == "custom":
        sel = set(wells)
        out, seen = [], set()
        for w in parse_well_list(scan.custom_order, plate):
            if w in sel and w not in seen:
                out.append(w)
                seen.add(w)
        return out + _line_order([w for w in wells if w not in seen], "rows")
    raise ValueError(f"Unknown well order '{order}'")


def _tile_grid(xs: List[float], ys: List[float], order: str = "rows_serpentine"):
    """Yield (tile_row, tile_col, dx, dy) in the chosen tile order."""
    cells = _line_order([(ri, ci) for ri in range(len(ys)) for ci in range(len(xs))],
                        order if order in LINE_ORDERS else "rows_serpentine")
    for ri, ci in cells:
        yield ri, ci, xs[ci], ys[ri]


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
    wells = order_wells(plate, selected_wells(plate, scan), scan)
    pts: List[ScanPoint] = []
    cover = plate.well_size + 2 * scan.margin_mm

    if scan.mode == "per_well":
        xs = tile_offsets(cover, fw, scan.overlap_pct)
        ys = tile_offsets(cover, fh, scan.overlap_pct)
        for (r, c) in wells:
            cx, cy = plate.well_center(r, c)
            for tr, tc, dx, dy in _tile_grid(xs, ys, scan.tile_order):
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
        for tr, tc, dx, dy in _tile_grid(xs, ys, scan.tile_order):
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
