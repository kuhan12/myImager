"""Software autofocus (Z sweep + sharpness metric) and plate focus maps.

Autofocus = move Z through a range, grab an image at every step, score its sharpness and move to the
best Z. Two passes: a coarse sweep over the whole range, then a fine sweep around the coarse peak;
the peak is refined by fitting a parabola through the best fine points. Every sweep runs upwards
(and the final move approaches from below) so backlash in the Z drive does not bias the result.

Focus map = autofocus at a few wells (e.g. the four corners and the centre), fitted with a plane
z = a + b*x + c*y over the plate: shows the plate tilt / bottom sag and gives a focus Z for any well.
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

METRICS = ("laplacian", "tenengrad", "brenner", "normvar")


# ------------------------------------------------------------------ sharpness
def focus_metric(img: np.ndarray, method: str = "laplacian", roi_pct: float = 50.0,
                 max_px: int = 1024) -> float:
    """Sharpness of the central roi_pct % of the image (higher = sharper). Brightness-normalised, so a
    slightly different exposure between steps does not move the peak."""
    if img.ndim == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = img.shape[:2]
    f = max(1.0, min(100.0, roi_pct)) / 100.0
    ch, cw = max(8, int(h * f)), max(8, int(w * f))
    y0, x0 = (h - ch) // 2, (w - cw) // 2
    roi = img[y0:y0 + ch, x0:x0 + cw].astype(np.float32)
    s = max_px / max(roi.shape)
    if s < 1:
        roi = cv2.resize(roi, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    mean = float(roi.mean())
    if mean <= 1e-6:
        return 0.0
    roi = roi / mean
    if method in ("laplacian", "tenengrad"):     # suppress pixel noise, which these would otherwise measure
        roi = cv2.GaussianBlur(roi, (0, 0), 1.0)
    if method == "tenengrad":
        gx = cv2.Sobel(roi, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(roi, cv2.CV_32F, 0, 1, ksize=3)
        return float(np.mean(gx * gx + gy * gy))
    if method == "brenner":
        d = roi[:, 2:] - roi[:, :-2]
        return float(np.mean(d * d))
    if method == "normvar":
        return float(roi.var())
    return float(cv2.Laplacian(roi, cv2.CV_32F, ksize=3).var())


# ------------------------------------------------------------------ autofocus
@dataclass
class AutofocusResult:
    z: float                                # best Z (mm)
    ok: bool
    message: str
    curve: List[Tuple[float, float]] = field(default_factory=list)   # (z mm, score), all steps

    @property
    def contrast(self) -> float:
        s = [v for _, v in self.curve]
        return max(s) / max(min(s), 1e-12) if s else 0.0


class AutofocusCancelled(Exception):
    pass


def _parabola_peak(zs: Sequence[float], vs: Sequence[float]) -> Optional[float]:
    if len(zs) < 3:
        return None
    a, b, _ = np.polyfit(np.asarray(zs), np.log(np.maximum(np.asarray(vs), 1e-12)), 2)
    if a >= 0:
        return None
    return float(-b / (2 * a))


def autofocus(move_z: Callable[[float], None], grab: Callable[[], np.ndarray], z_center: float,
              range_um: float = 100.0, coarse_um: float = 10.0, fine_um: float = 2.0,
              method: str = "laplacian", roi_pct: float = 50.0, backlash_um: float = 20.0,
              z_limits: Optional[Tuple[float, float]] = None, min_contrast: float = 1.1,
              log: Callable[[str], None] = lambda s: None,
              progress: Optional[Callable[[float, float], None]] = None,
              cancel: Optional[threading.Event] = None) -> AutofocusResult:
    """Find the sharpest Z around z_center (all Z in mm, steps in µm). move_z(z) must block until
    Z is there (and settled); grab() returns one image. The stage is left at the best Z (or at
    z_center if no focus was found)."""
    lo_lim, hi_lim = z_limits if z_limits else (-math.inf, math.inf)
    clamp = lambda z: min(max(z, lo_lim), hi_lim)
    curve: List[Tuple[float, float]] = []

    def sweep(z0: float, z1: float, step_mm: float) -> List[Tuple[float, float]]:
        n = max(1, int(round((z1 - z0) / step_mm)))
        zs = sorted({round(clamp(z0 + i * (z1 - z0) / n), 6) for i in range(n + 1)})
        move_z(clamp(zs[0] - backlash_um / 1000.0))         # approach from below
        out = []
        for z in zs:
            if cancel is not None and cancel.is_set():
                raise AutofocusCancelled()
            move_z(z)
            v = focus_metric(grab(), method, roi_pct)
            out.append((z, v))
            curve.append((z, v))
            if progress:
                progress(z, v)
        return out

    r = range_um / 1000.0
    c = coarse_um / 1000.0
    coarse = sweep(z_center - r, z_center + r, c)
    zs, vs = zip(*coarse)
    k = int(np.argmax(vs))
    contrast = max(vs) / max(min(vs), 1e-12)
    if contrast < min_contrast:                          # nothing in range: search both sides once
        log("Autofocus: no focus within the range - searching 2 ranges further on both sides")
        coarse += sweep(z_center - 3 * r, z_center - r, c) + sweep(z_center + r, z_center + 3 * r, c)
    elif k in (0, len(zs) - 1) and len(zs) > 2:          # peak at the edge: look one range further
        log("Autofocus: sharpest image at the edge of the range - extending the search")
        coarse += sweep(z_center + r, z_center + 3 * r, c) if k else sweep(z_center - 3 * r, z_center - r, c)
    coarse = sorted(dict(coarse).items())
    zs, vs = zip(*coarse)
    k = int(np.argmax(vs))
    contrast = max(vs) / max(min(vs), 1e-12)
    if contrast < min_contrast:
        move_z(clamp(z_center - backlash_um / 1000.0))
        move_z(clamp(z_center))
        return AutofocusResult(z_center, False, f"no focus found (sharpness varies only {contrast:.2f}x over the "
                                                f"range - empty field, too little light, or focus far away)", curve)
    zc = zs[k]
    fine = sweep(zc - c, zc + c, fine_um / 1000.0)
    fz, fv = zip(*fine)
    j = int(np.argmax(fv))
    sel = slice(max(0, j - 2), min(len(fz), j + 3))
    peak = _parabola_peak(fz[sel], fv[sel])
    if peak is None or not (fz[0] <= peak <= fz[-1]):
        peak = fz[j]
    z_best = clamp(peak)
    move_z(clamp(z_best - backlash_um / 1000.0))
    move_z(z_best)
    msg = (f"focus at Z {z_best:.4f} mm (sharpness {contrast:.1f}x min, {len(curve)} images)")
    log("Autofocus: " + msg)
    at_limit = z_limits is not None and (abs(z_best - lo_lim) < 1e-6 or abs(z_best - hi_lim) < 1e-6)
    if at_limit:
        return AutofocusResult(z_best, False, "focus is at a Z limit - check the limits / sample height", curve)
    return AutofocusResult(z_best, True, msg, curve)


# ------------------------------------------------------------------ focus map
@dataclass
class FocusPoint:
    well: str
    x: float          # plate mm
    y: float
    z: float          # stage Z mm


@dataclass
class FocusMap:
    points: List[FocusPoint] = field(default_factory=list)
    coef: Tuple[float, float, float] = (0.0, 0.0, 0.0)    # z = a + b*x + c*y

    def fit(self) -> "FocusMap":
        p = self.points
        if not p:
            self.coef = (0.0, 0.0, 0.0)
        elif len(p) < 3:
            self.coef = (float(np.mean([q.z for q in p])), 0.0, 0.0)
        else:
            A = np.array([[1.0, q.x, q.y] for q in p])
            sol, *_ = np.linalg.lstsq(A, np.array([q.z for q in p]), rcond=None)
            self.coef = tuple(float(v) for v in sol)
        return self

    def z_at(self, x: float, y: float) -> float:
        a, b, c = self.coef
        return a + b * x + c * y

    def residual_um(self) -> float:
        if len(self.points) < 4:
            return 0.0
        return float(np.sqrt(np.mean([(q.z - self.z_at(q.x, q.y)) ** 2 for q in self.points])) * 1000)

    def span_um(self, plate) -> float:
        """Focus difference between the highest and lowest corner of the plate's wells."""
        corners = [plate.well_center(r, c) for r in (0, plate.rows - 1) for c in (0, plate.cols - 1)]
        zs = [self.z_at(x, y) for x, y in corners]
        return (max(zs) - min(zs)) * 1000.0

    def to_list(self) -> List[dict]:
        return [vars(q) for q in self.points]

    @staticmethod
    def from_list(items) -> "FocusMap":
        return FocusMap([FocusPoint(**d) for d in (items or [])]).fit()


def default_map_wells(plate) -> List[str]:
    """Four corner wells (one in from the edge) and the centre."""
    from .plate import well_name
    r1, c1 = min(1, plate.rows - 1), min(1, plate.cols - 1)
    r2, c2 = max(plate.rows - 2, 0), max(plate.cols - 2, 0)
    names = [well_name(r1, c1), well_name(r1, c2), well_name(r2, c1), well_name(r2, c2),
             well_name(plate.rows // 2, plate.cols // 2)]
    return list(dict.fromkeys(names))


def depth_of_field_um(na: float, wavelength_um: float = 0.55, n: float = 1.0, pixel_um: float = 0.0) -> float:
    """Classical depth of field: λ·n/NA² + n·e/(M·NA) with e/M = pixel size at the sample."""
    if na <= 0:
        return 0.0
    return wavelength_um * n / na ** 2 + (n * pixel_um / na if pixel_um else 0.0)
