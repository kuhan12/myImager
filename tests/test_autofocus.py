"""Autofocus on a simulated microscope: blur grows with |z - true focus|, plus camera noise."""
import cv2
import numpy as np
import pytest

from wellscan.core.autofocus import (FocusMap, FocusPoint, autofocus, default_map_wells, focus_metric, METRICS)
from wellscan.core.plate import PRESETS


class FakeScope:
    def __init__(self, z_true, seed=0, texture=True, backlash_um=0.0):
        rng = np.random.default_rng(seed)
        base = rng.random((60, 60)).astype(np.float32)
        img = cv2.resize(base, (480, 480), interpolation=cv2.INTER_CUBIC)
        img += 0.5 * cv2.GaussianBlur(rng.random((480, 480)).astype(np.float32), (0, 0), 1.2)
        self.sharp = cv2.normalize(img, None, 30, 220, cv2.NORM_MINMAX) if texture else np.full((480, 480), 120, np.float32)
        self.z_true, self.z, self.rng, self.backlash = z_true, 0.0, rng, backlash_um / 1000
        self.last_dir, self.moves = 0, 0

    def move(self, z):
        d = np.sign(z - self.z)
        self.z = z
        self.moves += 1
        if d and d != self.last_dir:
            self.last_dir = d

    def optical_z(self):   # a drive with backlash lags behind when moving down
        return self.z + (self.backlash if self.last_dir < 0 else 0.0)

    def grab(self):
        sigma = 0.3 + abs(self.optical_z() - self.z_true) * 1000 / 4.0     # 4 µm per px of blur
        img = cv2.GaussianBlur(self.sharp, (0, 0), sigma)
        img = img + self.rng.normal(0, 2.0, img.shape).astype(np.float32)
        return np.clip(img, 0, 255).astype(np.uint8)


@pytest.mark.parametrize("method", METRICS)
def test_autofocus_finds_focus(method):
    s = FakeScope(z_true=5.0371)
    r = autofocus(s.move, s.grab, z_center=5.0, range_um=80, coarse_um=10, fine_um=2, method=method)
    assert r.ok, r.message
    assert abs(r.z - 5.0371) < 0.003, (method, r.z)
    assert abs(s.z - r.z) < 1e-9                     # stage left at focus


def test_autofocus_outside_range_extends():
    s = FakeScope(z_true=5.12)
    r = autofocus(s.move, s.grab, z_center=5.0, range_um=60, coarse_um=10, fine_um=2)
    assert r.ok and abs(r.z - 5.12) < 0.003


def test_autofocus_empty_field_fails_safely():
    s = FakeScope(z_true=5.0, texture=False)
    r = autofocus(s.move, s.grab, z_center=5.0, range_um=40, coarse_um=10)
    assert not r.ok and abs(s.z - 5.0) < 1e-9


def test_autofocus_respects_limits():
    s = FakeScope(z_true=5.0)
    r = autofocus(s.move, s.grab, z_center=4.98, range_um=50, coarse_um=10, z_limits=(4.95, 4.99))
    assert 4.95 <= s.z <= 4.99 and not r.ok


def test_metric_prefers_sharp():
    s = FakeScope(z_true=0.0)
    s.z = 0.0
    sharp = focus_metric(s.grab())
    s.z = 0.03
    assert focus_metric(s.grab()) < sharp


def test_focus_map_plane():
    p = PRESETS["96-well (SBS)"]
    wells = default_map_wells(p)
    assert wells[0] == "B2" and len(wells) == 5
    a, b, c = 5.0, 0.0004, -0.0002            # 0.4 µm/mm tilt in x, -0.2 in y
    pts = [FocusPoint(w, x, y, a + b * x + c * y) for w, (x, y) in
           zip(wells, [(23.4, 20.2), (104.4, 20.2), (23.4, 65.2), (104.4, 65.2), (68.4, 47.2)])]
    m = FocusMap(pts).fit()
    assert abs(m.z_at(14.38, 11.24) - (a + b * 14.38 + c * 11.24)) < 1e-9
    assert m.residual_um() < 1e-6
    assert abs(m.span_um(p) - (b * 99 + abs(c) * 63) * 1000) < 0.01
    assert FocusMap.from_list(m.to_list()).coef == pytest.approx(m.coef)


def test_drift_correction_shifts_focus_and_map():
    from wellscan.core.project import Project
    from wellscan.hw.autofocus_run import refocus_drift, scan_focus_z
    scope = FakeScope(z_true=4.015)

    class Z:
        connected, cfg = True, None
        def position(self): return scope.z
        def move_settled(self, z): scope.move(z)

    class Cam:
        def grab_one(self): return scope.grab()

    class Stage:
        def move_abs(self, x, y, wait=True): pass

    p = Project()
    p.scan.selected = ["B3"]
    p.focus.focus_mm, p.focus.af_timepoint_range_um = 4.0, 40
    dz = refocus_drift(Stage(), Z(), Cam(), p)
    assert dz == pytest.approx(15, abs=2.5)
    assert p.focus.focus_mm == pytest.approx(4.015, abs=0.0025)
    assert scan_focus_z(p) == p.focus.focus_mm
