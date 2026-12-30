"""Autofocus with the real hardware: Z stage + camera (+ XY stage for focus maps / drift correction)."""
from __future__ import annotations

import logging
import threading
from typing import Callable, List, Optional

import numpy as np

from ..core.autofocus import AutofocusResult, FocusMap, FocusPoint, autofocus, default_map_wells
from ..core.plate import parse_well_name
from ..core.project import Project
from ..core.scan import selected_wells

log = logging.getLogger(__name__)


def scan_focus_z(project: Project, well: Optional[str] = None) -> float:
    """Focus Z for a well (map) or for the scan (map at the centre of the scanned wells, else focus_mm)."""
    f = project.focus
    fm = FocusMap.from_list(f.focus_map)
    if not (f.use_map and fm.points):
        return f.focus_mm
    plate = project.plate
    if well:
        return fm.z_at(*plate.well_center(*parse_well_name(well)))
    wells = selected_wells(plate, project.scan) or plate.all_wells()
    xs, ys = zip(*(plate.well_center(r, c) for r, c in wells))
    return fm.z_at(float(np.mean(xs)), float(np.mean(ys)))


def autofocus_here(focus, camera, project: Project, z_center: Optional[float] = None,
                   range_um: Optional[float] = None, cancel: Optional[threading.Event] = None,
                   progress: Optional[Callable[[float, float], None]] = None) -> AutofocusResult:
    f = project.focus
    focus.cfg = f
    zc = focus.position() if z_center is None else z_center
    lim = (f.min_mm, f.max_mm) if f.max_mm > f.min_mm else None
    return autofocus(focus.move_settled, camera.grab_one, zc, range_um or f.af_range_um, f.af_coarse_um,
                     f.af_fine_um, f.af_metric, f.af_roi_pct, f.af_backlash_um, lim, log=log.info,
                     progress=progress, cancel=cancel)


def well_stage_xy(project: Project, well: str):
    r, c = parse_well_name(well)
    sx, sy = project.calib.plate_to_stage(project.plate, np.array([project.plate.well_center(r, c)]))[0]
    return float(sx), float(sy)


def measure_focus_map(stage, focus, camera, project: Project, wells: Optional[List[str]] = None,
                      cancel: Optional[threading.Event] = None,
                      status: Callable[[str], None] = lambda s: None) -> FocusMap:
    """Autofocus at every well of `wells` (default: 4 corners + centre) and fit a plane."""
    plate = project.plate
    wells = wells or [w.strip().upper() for w in project.focus.map_wells.replace(";", ",").split(",") if w.strip()] \
        or default_map_wells(plate)
    pts: List[FocusPoint] = []
    z = project.focus.focus_mm
    for k, w in enumerate(wells):
        if cancel is not None and cancel.is_set():
            break
        status(f"Focus map {k + 1}/{len(wells)}: {w}")
        stage.move_abs(*well_stage_xy(project, w))
        # the first well searches the full range, the next ones start from the previous result
        res = autofocus_here(focus, camera, project, z, None if k == 0 else max(project.focus.af_range_um / 2, 20),
                             cancel)
        if not res.ok:
            log.warning("Focus map: %s skipped (%s)", w, res.message)
            continue
        z = res.z
        x, y = plate.well_center(*parse_well_name(w))
        pts.append(FocusPoint(w, x, y, res.z))
        log.info("Focus map: %s at Z %.4f mm", w, res.z)
    fm = FocusMap(pts).fit()
    if pts:
        log.info("Focus map: %d wells, plate focus span %.1f µm, plane residual %.1f µm", len(pts),
                 fm.span_um(plate), fm.residual_um())
    return fm


def refocus_drift(stage, focus, camera, project: Project, cancel=None) -> Optional[float]:
    """Time-lapse drift correction: autofocus at the reference well and shift focus (and map) by the
    change. Returns the change in µm, or None if no focus was found (settings unchanged)."""
    f = project.focus
    well = (f.af_well or "").strip().upper()
    if not well:
        wl = selected_wells(project.plate, project.scan)
        from ..core.plate import well_name
        well = well_name(*wl[0]) if wl else "A1"
    stage.move_abs(*well_stage_xy(project, well))
    expected = scan_focus_z(project, well)
    res = autofocus_here(focus, camera, project, expected, f.af_timepoint_range_um, cancel)
    if not res.ok:
        log.warning("Drift autofocus at %s failed (%s) - keeping the previous focus", well, res.message)
        return None
    dz = res.z - expected
    f.focus_mm += dz
    for p in f.focus_map:
        p["z"] += dz
    log.info("Drift autofocus at %s: %+.1f µm (focus now %.4f mm)", well, dz * 1000, f.focus_mm)
    return dz * 1000
