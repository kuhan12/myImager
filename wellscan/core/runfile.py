"""Acquisition run folder: manifest.json + one image file per scan point.

Image file names:  {frame:05d}_{well|area}_r{tile_row}_c{tile_col}[_{channel}].{ext}
(frame = camera trigger number; single-channel runs have no channel suffix)
The manifest stores the full project and point list so a run can be stitched
later, on any machine, without the hardware.
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import List, Optional

import numpy as np

from .project import Project
from .scan import Frame, ScanPoint

MANIFEST = "manifest.json"


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-+." else "_" for ch in name)


def image_name(p: ScanPoint, ext: str, frame: Optional[Frame] = None) -> str:
    tag = p.well or "area"
    idx = frame.index if frame is not None else p.index
    ch = f"_{_safe(frame.channel_name)}" if frame is not None and frame.channel_name else ""
    return f"{idx:05d}_{tag}_r{p.tile_row}_c{p.tile_col}{ch}.{ext}"


def write_manifest(run_dir: Path, project: Project, points: List[ScanPoint], extra: Optional[dict] = None,
                   frames: Optional[List[Frame]] = None):
    run_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "created": _dt.datetime.now().isoformat(timespec="seconds"),
        "project": project.to_dict(),
        "points": [p.to_dict() for p in points],
    }
    if frames is not None:
        doc["frames"] = [f.to_dict() for f in frames]
    if extra:
        doc.update(extra)
    (run_dir / MANIFEST).write_text(json.dumps(doc, indent=1))


def read_manifest(run_dir: Path):
    doc = json.loads((Path(run_dir) / MANIFEST).read_text())
    project = Project.from_dict(doc["project"])
    points = [ScanPoint(**p) for p in doc["points"]]
    return project, points, doc


def manifest_frames(doc: dict, points: List[ScanPoint]) -> List[Frame]:
    """Frames of a run; runs written before multi-channel support have one frame per point."""
    if doc.get("frames"):
        return [Frame(**f) for f in doc["frames"]]
    return [Frame(p.index, p.index, 0, "", 1) for p in points]


def find_image(run_dir: Path, index: int) -> Optional[Path]:
    hits = sorted(Path(run_dir).glob(f"{index:05d}_*"))
    return hits[0] if hits else None


def save_image(path: Path, img: np.ndarray) -> None:
    ext = path.suffix.lower()
    if ext in (".tif", ".tiff"):
        import tifffile
        tifffile.imwrite(str(path), img)
    else:
        import cv2
        if not cv2.imwrite(str(path), img):
            raise IOError(f"Could not write {path}")


def load_image(path: Path) -> np.ndarray:
    ext = path.suffix.lower()
    if ext in (".tif", ".tiff"):
        import tifffile
        img = tifffile.imread(str(path))
    else:
        import cv2
        img = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if img is None:
            raise IOError(f"Could not read {path}")
    if img.ndim == 3 and img.shape[2] in (3, 4):
        import cv2
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.shape[2] == 3 else cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY)
    return img
