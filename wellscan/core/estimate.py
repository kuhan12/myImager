"""Rough run-time estimate including filter channels."""
from __future__ import annotations

from typing import List

from .project import Project
from .scan import Frame, ScanPoint, estimate_time_s

HANDSHAKE_MS = 20.0     # MCU handshake + camera readout margin per frame


def estimate_run_s(project: Project, points: List[ScanPoint], frames: List[Frame]) -> float:
    z, w = project.zaber, project.wheel
    chans = w.active_channels()
    move = estimate_time_s(points, z.speed_mm_s, z.accel_mm_s2, z.settle_ms, 0.0)
    exposure = {i: (c.exposure_us if w.mode != "none" else project.camera.exposure_us) / 1000.0
                for i, c in enumerate(chans)}
    t_frames = sum(exposure.get(f.channel, 0.0) + HANDSHAKE_MS for f in frames) / 1000.0
    if w.mode == "per_pass":
        wheel_move = w.index_dist_deg / max(w.speed_deg_s, 1.0) + w.settle_ms / 1000.0
        return len(chans) * move + t_frames + len(chans) * (wheel_move + 1.0)   # +1 s re-arm per pass
    if w.mode == "per_position":
        changes = sum(1 for a, b in zip(frames, frames[1:]) if a.filter_index != b.filter_index)
        step = w.index_dist_deg / max(w.speed_deg_s, 1.0) + w.settle_ms / 1000.0
        return move + t_frames + changes * step
    return move + t_frames


def compare_scan_orders(project: Project) -> List[dict]:
    """Estimated run time of every well order x tile order for the current plate, optics and stage
    settings, fastest first. Only the path changes between rows; exposure, settle and handshake
    per image are the same for all (reported as 'fixed_s')."""
    import copy

    from .scan import LINE_ORDERS, build_frames, path_length_mm, plan_scan

    scan0 = project.scan
    well_orders = list(LINE_ORDERS)
    if scan0.well_order == "blocks":
        well_orders.append("blocks")
    if scan0.well_order == "custom" and scan0.custom_order.strip():
        well_orders.append("custom")
    if scan0.mode == "area":                  # one grid over all wells: only the tile order matters
        well_orders = [scan0.well_order]
    out = []
    for wo in well_orders:
        for to in LINE_ORDERS:
            pr = copy.deepcopy(project)
            pr.scan.well_order, pr.scan.tile_order = wo, to
            pts = plan_scan(pr.plate, pr.optics, pr.scan, pr.calib)
            if not pts:
                continue
            frames = build_frames(pts, pr.wheel)
            total = estimate_run_s(pr, pts, frames)
            z = pr.zaber
            move = estimate_time_s(pts, z.speed_mm_s, z.accel_mm_s2, 0.0, 0.0)
            out.append({"well_order": wo, "tile_order": to, "seconds": total, "move_s": move,
                        "fixed_s": total - move, "path_mm": path_length_mm(pts), "positions": len(pts)})
    out.sort(key=lambda r: r["seconds"])
    return out
