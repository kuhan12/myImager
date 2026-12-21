"""Stitch scan tiles into one image per well.

1. Every tile is placed at its *nominal* position, computed from the plate
   coordinates of the scan point and the object-side pixel size.
2. Optional refinement: phase correlation on every overlapping tile pair
   gives a measured relative shift; a weighted least-squares solve over all
   pairs yields a consistent correction per tile (robust to single bad pairs).
3. Tiles are blended with a feathered weight (linear ramp to the tile edge).
4. The well region is cropped (and optionally masked for round wells).
"""
from __future__ import annotations

import math
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .plate import PlateDef, parse_well_name, well_name
from .project import Project, StitchSettings
from .runfile import find_image, load_image, manifest_frames, read_manifest, save_image
from .scan import Frame, ScanPoint, selected_wells, _order_wells


@dataclass
class Tile:
    point: ScanPoint
    img: np.ndarray        # oriented, rotated, scaled, float32
    weight: np.ndarray     # float32 feather weight (0 outside valid area)
    x: float               # top-left in canvas pixels
    y: float


class _ImageCache:
    def __init__(self, loader: Callable[[int], np.ndarray], size: int = 8):
        self.loader, self.size = loader, size
        self.data: "OrderedDict[int, Tuple[np.ndarray, np.ndarray]]" = OrderedDict()

    def get(self, idx: int):
        if idx in self.data:
            self.data.move_to_end(idx)
            return self.data[idx]
        v = self.loader(idx)
        self.data[idx] = v
        if len(self.data) > self.size:
            self.data.popitem(last=False)
        return v


def feather_weight(h: int, w: int) -> np.ndarray:
    wx = np.minimum(np.arange(w) + 1, w - np.arange(w)).astype(np.float32)
    wy = np.minimum(np.arange(h) + 1, h - np.arange(h)).astype(np.float32)
    return np.outer(wy / wy.max(), wx / wx.max()).astype(np.float32)


_WEIGHTS: Dict[tuple, np.ndarray] = {}


def _weight_for(h: int, w: int, angle: float, scale: float, blend: str) -> np.ndarray:
    """Feather weight for a tile geometry - computed once and shared by all tiles."""
    key = (h, w, round(angle, 6), round(scale, 6), blend)
    wt = _WEIGHTS.get(key)
    if wt is None:
        wt = feather_weight(h, w) if blend == "feather" else np.ones((h, w), np.float32)
        if abs(angle) > 1e-6:
            M = cv2.getRotationMatrix2D((w / 2 - 0.5, h / 2 - 0.5), angle, 1.0)
            wt = cv2.warpAffine(wt, M, (w, h), flags=cv2.INTER_LINEAR, borderValue=0)
        if abs(scale - 1.0) > 1e-6:
            wt = cv2.resize(wt, (max(1, round(w * scale)), max(1, round(h * scale))),
                            interpolation=cv2.INTER_LINEAR)
        wt = (np.maximum(wt, 1e-6) * (wt > 0)).astype(np.float32)
        if len(_WEIGHTS) > 8:
            _WEIGHTS.clear()
        _WEIGHTS[key] = wt
    return wt


def prepare_tile(raw: np.ndarray, project: Project, scale: float, blend: str):
    """Orient + fine-rotate + rescale a raw camera image. Returns (img, weight).

    The image keeps its camera dtype (uint8 / uint16) to limit memory; the stitcher
    converts only the regions it works on to float.
    """
    o = project.optics
    img = o.orient(raw)
    h, w = img.shape[:2]
    if abs(o.fine_angle_deg) > 1e-6:
        M = cv2.getRotationMatrix2D((w / 2 - 0.5, h / 2 - 0.5), o.fine_angle_deg, 1.0)
        img = cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_LINEAR, borderValue=0)
    if abs(scale - 1.0) > 1e-6:
        interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
        img = cv2.resize(img, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=interp)
    return img, _weight_for(h, w, o.fine_angle_deg, scale, blend)


# ---------------------------------------------------------------- registration
def _rect(t: Tile):
    h, w = t.img.shape[:2]
    return t.x, t.y, t.x + w, t.y + h


def measure_pair(a: Tile, b: Tile, min_overlap: int = 32, max_dim: int = 1024):
    """Return (dx, dy, response): measured correction (delta_b - delta_a) in canvas px."""
    ax0, ay0, ax1, ay1 = _rect(a)
    bx0, by0, bx1, by1 = _rect(b)
    x0, y0 = max(ax0, bx0), max(ay0, by0)
    x1, y1 = min(ax1, bx1), min(ay1, by1)
    if x1 - x0 < min_overlap or y1 - y0 < min_overlap:
        return None
    x0, y0, x1, y1 = int(math.ceil(x0)), int(math.ceil(y0)), int(math.floor(x1)), int(math.floor(y1))
    ra = a.img[y0 - int(round(a.y)):y1 - int(round(a.y)), x0 - int(round(a.x)):x1 - int(round(a.x))]
    rb = b.img[y0 - int(round(b.y)):y1 - int(round(b.y)), x0 - int(round(b.x)):x1 - int(round(b.x))]
    hh, ww = min(ra.shape[0], rb.shape[0]), min(ra.shape[1], rb.shape[1])
    if hh < min_overlap or ww < min_overlap:
        return None
    ra, rb = ra[:hh, :ww].astype(np.float32), rb[:hh, :ww].astype(np.float32)
    f = 1.0
    if max(hh, ww) > max_dim:
        f = max_dim / max(hh, ww)
        ra = cv2.resize(ra, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        rb = cv2.resize(rb, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    ra = ra - ra.mean()
    rb = rb - rb.mean()
    if ra.std() < 1e-3 or rb.std() < 1e-3:   # featureless (e.g. empty well area)
        return None
    win = cv2.createHanningWindow((ra.shape[1], ra.shape[0]), cv2.CV_32F)
    (sx, sy), resp = cv2.phaseCorrelate(ra.astype(np.float32), rb.astype(np.float32), win)
    # rb(u) = ra(u - s)  ->  content in b appears at +s  ->  b must move by -s
    return -sx / f, -sy / f, float(resp)


def refine_positions(tiles: List[Tile], st: StitchSettings, log: Callable[[str], None] = print) -> int:
    n = len(tiles)
    if n < 2:
        return 0
    rows_x, rows_y, rhs_x, rhs_y, wts = [], [], [], [], []
    used = 0
    for i in range(n):
        for j in range(i + 1, n):
            m = measure_pair(tiles[i], tiles[j])
            if m is None:
                continue
            dx, dy, resp = m
            if resp < st.min_response or abs(dx) > st.max_shift_px or abs(dy) > st.max_shift_px:
                continue
            row = np.zeros(n)
            row[j], row[i] = 1.0, -1.0
            rows_x.append(row); rhs_x.append(dx)
            rows_y.append(row); rhs_y.append(dy)
            wts.append(resp)
            used += 1
    if not used:
        return 0
    prior = 0.01   # weak pull towards the nominal (stage) positions
    A = np.vstack([np.array(rows_x) * np.array(wts)[:, None], prior * np.eye(n)])
    bx = np.concatenate([np.array(rhs_x) * np.array(wts), np.zeros(n)])
    by = np.concatenate([np.array(rhs_y) * np.array(wts), np.zeros(n)])
    ddx = np.linalg.lstsq(A, bx, rcond=None)[0]
    ddy = np.linalg.lstsq(A, by, rcond=None)[0]
    # keep the mosaic centred on the stage coordinates (remove common shift)
    ddx -= ddx.mean(); ddy -= ddy.mean()
    for t, ex, ey in zip(tiles, ddx, ddy):
        t.x += ex
        t.y += ey
    return used


# --------------------------------------------------------------------- blending
def blend(tiles: List[Tile], w: int, h: int) -> np.ndarray:
    acc = np.zeros((h, w), np.float32)
    wsum = np.zeros((h, w), np.float32)
    for t in tiles:
        th, tw = t.img.shape[:2]
        x, y = int(round(t.x)), int(round(t.y))
        cx0, cy0 = max(0, x), max(0, y)
        cx1, cy1 = min(w, x + tw), min(h, y + th)
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        sx0, sy0 = cx0 - x, cy0 - y
        sub_i = t.img[sy0:sy0 + (cy1 - cy0), sx0:sx0 + (cx1 - cx0)]
        sub_w = t.weight[sy0:sy0 + (cy1 - cy0), sx0:sx0 + (cx1 - cx0)]
        acc[cy0:cy1, cx0:cx1] += sub_i.astype(np.float32) * sub_w
        wsum[cy0:cy1, cx0:cx1] += sub_w
    out = np.zeros_like(acc)
    np.divide(acc, wsum, out=out, where=wsum > 0)
    return out


# ------------------------------------------------------------------ main entry
def well_tiles(project: Project, points: List[ScanPoint], r: int, c: int) -> List[ScanPoint]:
    plate, scan = project.plate, project.scan
    name = well_name(r, c)
    if scan.mode == "per_well":
        return [p for p in points if p.well == name]
    fw, fh = project.optics.fov_mm()
    cx, cy = plate.well_center(r, c)
    half = plate.well_size / 2 + scan.margin_mm
    return [p for p in points
            if abs(p.plate_x - cx) < half + fw / 2 and abs(p.plate_y - cy) < half + fh / 2]


def _well_geometry(project: Project, st: StitchSettings, r: int, c: int):
    plate = project.plate
    pix_mm = project.optics.object_pixel_um() / 1000.0 / st.output_scale
    cover = plate.well_size + 2 * project.scan.margin_mm
    cx, cy = plate.well_center(r, c)
    return pix_mm, cx - cover / 2, cy - cover / 2, int(math.ceil(cover / pix_mm))


def _channel_offset(project: Project, ci: int, scale: float) -> Tuple[float, float]:
    chans = project.wheel.active_channels()
    if 0 <= ci < len(chans) and project.wheel.mode != "none":
        return chans[ci].offset_x_px * scale, chans[ci].offset_y_px * scale
    return 0.0, 0.0


def _load_tiles(project, wpts, fmap, ci, cache, pix_mm, ox, oy, offset, log, positions=None) -> List[Tile]:
    tiles: List[Tile] = []
    for p in wpts:
        fidx = fmap.get((p.index, ci))
        if fidx is None:
            continue
        try:
            img, wt = cache.get(fidx)
        except FileNotFoundError:
            log(f"  missing image for frame {fidx} ({p.well or 'area'}, channel {ci})")
            continue
        th, tw = img.shape[:2]
        if positions is not None and p.index in positions:
            x, y = positions[p.index]
        else:
            x = (p.plate_x - ox) / pix_mm - tw / 2
            y = (p.plate_y - oy) / pix_mm - th / 2
        tiles.append(Tile(p, img, wt, x + offset[0], y + offset[1]))
    return tiles


def _mask(project: Project, out: np.ndarray, pix_mm: float, st: StitchSettings):
    plate = project.plate
    if st.mask_round and plate.well_shape == "round":
        size = out.shape[0]
        yy, xx = np.ogrid[:size, :size]
        rad = plate.well_size / 2 / pix_mm
        out[(xx - size / 2 + 0.5) ** 2 + (yy - size / 2 + 0.5) ** 2 > rad * rad] = 0
    return out


def stitch_well_channels(project: Project, points: List[ScanPoint], frames: List[Frame], r: int, c: int,
                         cache: "_ImageCache", st: StitchSettings,
                         log: Callable[[str], None] = print) -> Dict[int, np.ndarray]:
    """Stitch every channel of one well. Tile positions are registered on the reference
    channel and reused for the others, so all channels stay pixel-aligned."""
    pix_mm, ox, oy, size = _well_geometry(project, st, r, c)
    wpts = well_tiles(project, points, r, c)
    fmap = {(f.point, f.channel): f.index for f in frames}
    chans = sorted({f.channel for f in frames})
    names = {f.channel: f.channel_name for f in frames}
    ref = next((ci for ci in chans if names[ci] and names[ci] == st.reference_channel), chans[0])

    out: Dict[int, np.ndarray] = {}
    ref_off = _channel_offset(project, ref, st.output_scale)
    tiles = _load_tiles(project, wpts, fmap, ref, cache, pix_mm, ox, oy, ref_off, log)
    if not tiles:
        return out
    if st.refine and len(tiles) > 1:
        refine_positions(tiles, st, log)
    # registered position of every point, without the channel offset
    positions = {t.point.index: (t.x - ref_off[0], t.y - ref_off[1]) for t in tiles}
    out[ref] = _mask(project, blend(tiles, size, size), pix_mm, st)
    del tiles
    for ci in chans:
        if ci == ref:
            continue
        off = _channel_offset(project, ci, st.output_scale)
        own = st.register_each_channel
        tiles = _load_tiles(project, wpts, fmap, ci, cache, pix_mm, ox, oy, off, log,
                            positions=None if own else positions)
        if not tiles:
            continue
        if own and st.refine and len(tiles) > 1:
            refine_positions(tiles, st, log)
        out[ci] = _mask(project, blend(tiles, size, size), pix_mm, st)
    return out


def stitch_well(project: Project, points: List[ScanPoint], r: int, c: int,
                cache: "_ImageCache", st: StitchSettings,
                log: Callable[[str], None] = print) -> Optional[np.ndarray]:
    """Single-channel convenience wrapper (frame index == point index)."""
    frames = [Frame(p.index, p.index, 0, "", 1) for p in points]
    res = stitch_well_channels(project, points, frames, r, c, cache, st, log)
    return res.get(0)


def stitch_run(run_dir: str | Path, out_dir: str | Path | None = None,
               settings: StitchSettings | None = None,
               wells: Optional[List[str]] = None,
               progress: Callable[[int, int, str], None] | None = None,
               log: Callable[[str], None] = print,
               cancel: Optional[threading.Event] = None) -> List[Path]:
    """Stitch a run folder. Single channel: <out>/A1.tif. Multi-channel: <out>/<channel>/A1.tif
    plus <out>/A1_channels.tif (ImageJ hyperstack) when enabled."""
    run_dir = Path(run_dir)
    project, points, doc = read_manifest(run_dir)
    frames = manifest_frames(doc, points)
    st = settings or project.stitch
    out_dir = Path(out_dir) if out_dir else run_dir / "stitched"
    out_dir.mkdir(parents=True, exist_ok=True)
    scale = st.output_scale
    dtype_holder = {}
    chans = sorted({f.channel for f in frames})
    names = {f.channel: (f.channel_name or f"ch{f.channel}") for f in frames}
    multi = len(chans) > 1 or any(f.channel_name for f in frames)

    def loader(idx: int):
        path = find_image(run_dir, idx)
        if path is None:
            raise FileNotFoundError(idx)
        raw = load_image(path)
        dtype_holder.setdefault("dtype", raw.dtype)
        return prepare_tile(raw, project, scale, st.blend)

    # per-well tiles are used once; area-mode tiles are shared by neighbouring wells
    cache = _ImageCache(loader, size=4 * len(chans) if project.scan.mode == "per_well" else 16 * len(chans))
    if wells:
        wl = [parse_well_name(w) for w in wells]
    else:
        wl = _order_wells(project.plate, selected_wells(project.plate, project.scan), project.scan.well_order)
    ext = "png" if st.output_format == "png" else "tif"
    results: List[Path] = []
    thumbs: Dict[int, Dict[Tuple[int, int], np.ndarray]] = {ci: {} for ci in chans}
    for k, (r, c) in enumerate(wl):
        if cancel is not None and cancel.is_set():
            log("Stitching cancelled")
            break
        name = well_name(r, c)
        if progress:
            progress(k, len(wl), name)
        res = stitch_well_channels(project, points, frames, r, c, cache, st, log)
        if not res:
            log(f"{name}: no images, skipped")
            continue
        dt = dtype_holder.get("dtype", np.uint8)
        maxv = np.iinfo(dt).max if np.issubdtype(dt, np.integer) else 1.0
        stack = []
        for ci in chans:
            if ci not in res:
                continue
            img = np.clip(res[ci], 0, maxv).astype(dt)
            folder = out_dir / names[ci] if multi else out_dir
            folder.mkdir(exist_ok=True)
            path = folder / f"{name}.{ext}"
            save_image(path, img)
            results.append(path)
            thumbs[ci][(r, c)] = _thumb(img, 160)
            stack.append(img)
        if multi and st.multichannel_tiff and len(stack) == len(chans) and len(stack) > 1:
            import tifffile
            tifffile.imwrite(str(out_dir / f"{name}_channels.tif"), np.stack(stack), imagej=True,
                             metadata={"axes": "CYX", "Labels": [names[ci] for ci in chans]})
        h, w = stack[0].shape
        log(f"{name}: {w}x{h} px, {len(stack)} channel(s)")
    for ci in chans:
        if thumbs[ci]:
            folder = out_dir / names[ci] if multi else out_dir
            save_image(folder / "overview.png", _overview(project.plate, thumbs[ci], 160))
    if progress:
        progress(len(wl), len(wl), "done")
    return results


def _to8(img: np.ndarray) -> np.ndarray:
    if img.dtype == np.uint8:
        return img
    f = img.astype(np.float32)
    hi = np.percentile(f, 99.8) if f.size else 1.0
    return np.clip(f * (255.0 / max(hi, 1e-6)), 0, 255).astype(np.uint8)


def _thumb(img: np.ndarray, size: int) -> np.ndarray:
    return cv2.resize(_to8(img), (size, size), interpolation=cv2.INTER_AREA)


def _overview(plate: PlateDef, thumbs, size: int) -> np.ndarray:
    """Thumbnail montage in plate layout, cropped to the rows/columns that were stitched."""
    pad = 4
    rows = [r for r, _ in thumbs]
    cols = [c for _, c in thumbs]
    r0, c0 = min(rows), min(cols)
    nr, nc = max(rows) - r0 + 1, max(cols) - c0 + 1
    ov = np.full((nr * (size + pad) + pad, nc * (size + pad) + pad), 40, np.uint8)
    for (r, c), t in thumbs.items():
        y, x = pad + (r - r0) * (size + pad), pad + (c - c0) * (size + pad)
        ov[y:y + size, x:x + size] = t
        cv2.putText(ov, well_name(r, c), (x + 4, y + 16), cv2.FONT_HERSHEY_SIMPLEX, 0.45, 255, 1, cv2.LINE_AA)
    return ov
