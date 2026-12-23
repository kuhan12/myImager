"""Camera + optics model: object-side pixel size, field of view and image orientation.

Default sensor values are for the Basler ace 2 Pro a2A4504-18umPRO
(Sony IMX541, 4512 x 4512 px, 2.74 um pixels, ~12.4 x 12.4 mm).
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Tuple

import numpy as np


@dataclass
class OpticsDef:
    sensor_px_x: int = 4512
    sensor_px_y: int = 4512
    pixel_um: float = 2.74            # sensor pixel pitch
    binning: int = 1
    roi_w: int = 0                    # 0 -> full sensor width
    roi_h: int = 0                    # 0 -> full sensor height

    # How the object-side scale is determined
    #   "magnification": user gives the optical magnification
    #   "lens": thin lens, M = f / (d_o - f)   (focal length + object distance)
    #   "measured": user gives calibrated um/pixel (e.g. from a stage micrometer)
    scale_mode: str = "magnification"
    magnification: float = 1.0
    focal_length_mm: float = 50.0
    object_distance_mm: float = 150.0   # lens front principal plane -> focal (object) plane
    measured_um_per_px: float = 2.74

    # Image orientation relative to the plate.  The stitcher first rotates the
    # raw image by rot90 * 90 deg CCW (np.rot90), then mirrors it horizontally
    # if mirror is true, so that image +x = plate +x (column) and image +y =
    # plate +y (row).  fine_angle_deg corrects a small camera rotation.
    rot90: int = 0
    mirror: bool = False
    fine_angle_deg: float = 0.0
    # Where the camera looks from. Stitched images are always shown as seen from ABOVE
    # (A1 top-left). A camera BELOW the plate (inverted microscope, looking up through the
    # well bottom) sees the plate mirrored left-right, so the stitcher mirrors it back.
    #   "top": camera above the plate, looking down      "bottom": camera below, looking up
    camera_side: str = "top"

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "OpticsDef":
        known = {k: d[k] for k in OpticsDef.__dataclass_fields__ if k in d}
        return OpticsDef(**known)

    # ------------------------------------------------------------ derived
    def effective_magnification(self) -> float:
        if self.scale_mode == "lens":
            f, do = self.focal_length_mm, self.object_distance_mm
            if do <= f:
                raise ValueError("Object distance must be larger than the focal length")
            return f / (do - f)
        if self.scale_mode == "measured":
            return self.pixel_um * self.binning / self.measured_um_per_px
        if self.magnification <= 0:
            raise ValueError("Magnification must be > 0")
        return self.magnification

    def image_distance_mm(self) -> float:
        """Thin-lens image distance (lens -> sensor), informative only."""
        f, do = self.focal_length_mm, self.object_distance_mm
        return 1.0 / (1.0 / f - 1.0 / do)

    def object_pixel_um(self) -> float:
        """Size of one (binned) camera pixel projected onto the sample."""
        if self.scale_mode == "measured":
            return self.measured_um_per_px
        return self.pixel_um * self.binning / self.effective_magnification()

    def image_size_px(self) -> Tuple[int, int]:
        """Raw image size (w, h) delivered by the camera."""
        w = self.roi_w or self.sensor_px_x // self.binning
        h = self.roi_h or self.sensor_px_y // self.binning
        return int(w), int(h)

    def oriented_size_px(self) -> Tuple[int, int]:
        w, h = self.image_size_px()
        return (h, w) if self.rot90 % 2 else (w, h)

    def fov_mm(self) -> Tuple[float, float]:
        """Field of view along plate x / plate y (after orientation)."""
        w, h = self.oriented_size_px()
        p = self.object_pixel_um() / 1000.0
        return w * p, h * p

    def orient(self, img: np.ndarray) -> np.ndarray:
        """Apply rot90/mirror (camera mounting) and the camera side so the image axes match the
        plate axes as seen from above."""
        out = np.rot90(img, self.rot90 % 4) if self.rot90 % 4 else img
        if self.mirror != (self.camera_side == "bottom"):
            out = out[:, ::-1]
        return np.ascontiguousarray(out)
