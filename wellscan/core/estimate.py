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
