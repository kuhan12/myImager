"""Plate -> stage coordinate transform.

The camera is fixed; the stage moves the plate.  For every plate point P (mm,
plate coordinates) we need the stage position S (mm, stage axes) that puts P
under the optical axis (image centre).  This is modelled as an affine map

        S = A @ P + b

Taught points (well name + stage position read back while the well centre is
on the crosshair) determine the map:

    0 points: A from the axis settings, b from the manual "A1 stage position"
    1 point : A from the axis settings, b solved from the point
    2 points: similarity (rotation + uniform scale, mirror from axis settings)
    3+      : full affine least squares (handles skew / unequal scale)
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import List, Tuple

import numpy as np

from .plate import PlateDef, parse_well_name


@dataclass
class TaughtPoint:
    well: str
    stage_x: float
    stage_y: float


@dataclass
class StageCalibration:
    # Base axis relation used with < 3 taught points
    swap_axes: bool = False        # stage X moves along plate y
    x_sign: int = -1               # stage +X moves the image towards plate -x (typical)
    y_sign: int = -1
    a1_stage_x: float = 50.0       # manual A1 stage position (used when no points taught)
    a1_stage_y: float = 60.0
    points: List[TaughtPoint] = field(default_factory=list)

    # Stage travel limits (mm). X-ASR100B120B: 100 mm x 120 mm.
    x_min: float = 0.0
    x_max: float = 100.0
    y_min: float = 0.0
    y_max: float = 120.0

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @staticmethod
    def from_dict(d: dict) -> "StageCalibration":
        d = dict(d)
        pts = [TaughtPoint(**p) for p in d.pop("points", [])]
        known = {k: d[k] for k in StageCalibration.__dataclass_fields__ if k in d}
        c = StageCalibration(**known)
        c.points = pts
        return c

    # ------------------------------------------------------------ transform
    def base_matrix(self) -> np.ndarray:
        if self.swap_axes:
            return np.array([[0.0, self.x_sign], [self.y_sign, 0.0]])
        return np.array([[float(self.x_sign), 0.0], [0.0, float(self.y_sign)]])

    def solve(self, plate: PlateDef) -> Tuple[np.ndarray, np.ndarray, float]:
        """Return (A, b, rms_residual_mm)."""
        P, S = [], []
        for p in self.points:
            r, c = parse_well_name(p.well)
            P.append(plate.well_center(r, c))
            S.append((p.stage_x, p.stage_y))
        P = np.asarray(P, float).reshape(-1, 2)
        S = np.asarray(S, float).reshape(-1, 2)
        A0 = self.base_matrix()
        n = len(P)
        if n == 0:
            a1 = np.array(plate.well_center(0, 0))
            b = np.array([self.a1_stage_x, self.a1_stage_y]) - A0 @ a1
            return A0, b, 0.0
        if n == 1:
            b = S[0] - A0 @ P[0]
            return A0, b, 0.0
        if n == 2:
            # Similarity: S = s * R(theta) @ A0 @ P + b
            Q = (A0 @ P.T).T
            dq, ds = Q[1] - Q[0], S[1] - S[0]
            if np.linalg.norm(dq) < 1e-9:
                raise ValueError("Taught points must be different wells")
            scale = np.linalg.norm(ds) / np.linalg.norm(dq)
            theta = np.arctan2(ds[1], ds[0]) - np.arctan2(dq[1], dq[0])
            R = np.array([[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]])
            A = scale * R @ A0
            b = S[0] - A @ P[0]
            return A, b, 0.0
        # Full affine least squares
        M = np.hstack([P, np.ones((n, 1))])
        sol, *_ = np.linalg.lstsq(M, S, rcond=None)
        A = sol[:2].T
        b = sol[2]
        if abs(np.linalg.det(A)) < 1e-9:
            raise ValueError("Taught points are collinear - teach a third well off the line")
        res = S - (M @ sol)
        rms = float(np.sqrt(np.mean(np.sum(res ** 2, axis=1))))
        return A, b, rms

    def plate_to_stage(self, plate: PlateDef, pts: np.ndarray) -> np.ndarray:
        A, b, _ = self.solve(plate)
        pts = np.asarray(pts, float).reshape(-1, 2)
        return (A @ pts.T).T + b

    def stage_to_plate(self, plate: PlateDef, pts: np.ndarray) -> np.ndarray:
        A, b, _ = self.solve(plate)
        pts = np.asarray(pts, float).reshape(-1, 2)
        return (np.linalg.inv(A) @ (pts - b).T).T

    def describe(self, plate: PlateDef) -> str:
        try:
            A, b, rms = self.solve(plate)
        except ValueError as e:
            return f"Calibration error: {e}"
        # express relative to the nominal axis relation (signs / swap)
        R = A @ np.linalg.inv(self.base_matrix())
        sx = np.linalg.norm(R[:, 0])
        sy = np.linalg.norm(R[:, 1])
        ang = np.degrees(np.arctan2(R[1, 0], R[0, 0]))
        mode = {0: "manual A1", 1: "1-point (offset)", 2: "2-point (similarity)"}.get(
            len(self.points), f"{len(self.points)}-point affine")
        return (f"Mode: {mode}\nScale x/y: {sx:.5f} / {sy:.5f}\n"
                f"Plate rotation: {ang:.3f} deg\nRMS residual: {rms * 1000:.1f} um")
