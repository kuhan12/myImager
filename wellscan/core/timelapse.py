"""Time-lapse experiments: folder layout, experiment log, time stamps and videos.

    <output>/<experiment>/
        experiment.json          settings, well names, one entry per acquired time point
        t0000/  t0001/ ...       one normal run folder per time point (manifest, tiles, stitched/)
        videos/                  <well>_<name>.mp4 per well, plate.mp4 for the whole plate
                                 (multi-channel: videos/<channel>/...)

Stitched images stay unmodified (they are the measurement); time stamps are drawn on the
video frames and, optionally, on separate JPEG copies (stitched/stamped/).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .plate import parse_well_name, well_name
from .project import ExperimentSettings, Project
from .runfile import find_image, load_image, manifest_frames, read_manifest

log = logging.getLogger(__name__)
EXPERIMENT_FILE = "experiment.json"


# ------------------------------------------------------------------ schedule / log
def timepoint_offsets_s(exp: ExperimentSettings) -> List[float]:
    """Planned start of every time point, seconds after the first one."""
    return [k * exp.interval_min * 60.0 for k in range(exp.n_timepoints())]


def timepoint_dir(exp_dir: Path, k: int) -> Path:
    return Path(exp_dir) / f"t{k:04d}"


def format_elapsed(seconds: float) -> str:
    m = int(round(max(seconds, 0) / 60.0))
    d, m = divmod(m, 1440)
    h, m = divmod(m, 60)
    return f"T+{d}d {h:02d}:{m:02d}" if d else f"T+{h:02d}:{m:02d}"


def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip()).strip("_")


class ExperimentLog:
    """experiment.json, rewritten after every time point (atomic replace)."""

    def __init__(self, exp_dir: Path):
        self.path = Path(exp_dir) / EXPERIMENT_FILE
        self.lock = threading.Lock()
        self.doc: dict = json.loads(self.path.read_text()) if self.path.exists() else {}

    def create(self, project: Project, n_points: int):
        e = project.experiment
        self.doc = {"name": e.name or self.path.parent.name, "created": dt.datetime.now().isoformat(timespec="seconds"),
                    "settings": project.to_dict()["experiment"], "positions_per_timepoint": n_points,
                    "planned_timepoints": e.n_timepoints(), "timepoints": []}
        self.save()

    def save(self):
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.doc, indent=1))
            tmp.replace(self.path)

    def add(self, entry: dict):
        with self.lock:
            self.doc.setdefault("timepoints", []).append(entry)
        self.save()

    def update(self, index: int, **kw):
        with self.lock:
            for tp in self.doc.get("timepoints", []):
                if tp["index"] == index:
                    tp.update(kw)
        self.save()

    @property
    def timepoints(self) -> List[dict]:
        return list(self.doc.get("timepoints", []))


def delete_tiles(run_dir: Path) -> int:
    """Delete the raw tile images of a run (manifest and stitched/ are kept)."""
    _, points, doc = read_manifest(run_dir)
    n = 0
    for f in manifest_frames(doc, points):
        p = find_image(run_dir, f.index)
        if p is not None:
            p.unlink()
            n += 1
    return n


# ------------------------------------------------------------------ time stamp
_CORNERS = {"top-left", "top-right", "bottom-left", "bottom-right"}


def stamp_lines(exp: ExperimentSettings, well: str, elapsed_s: float, clock: Optional[dt.datetime]) -> List[str]:
    lines = []
    if exp.stamp_name:
        label = exp.label(well)
        lines.append(label if label == well else f"{well}  {label}")
    t = []
    if exp.stamp_elapsed:
        t.append(format_elapsed(elapsed_s))
    if exp.stamp_clock and clock is not None:
        t.append(clock.strftime("%Y-%m-%d %H:%M"))
    if t:
        lines.append("   ".join(t))
    return lines


def draw_stamp(img: np.ndarray, lines: List[str], position: str = "top-left", size_pct: float = 4.0) -> np.ndarray:
    """Draw white text on a dark box into an 8-bit grey or BGR image (in place, returned)."""
    if not lines:
        return img
    h, w = img.shape[:2]
    font = cv2.FONT_HERSHEY_SIMPLEX
    px = max(8.0, h * size_pct / 100.0)                 # wanted text height in pixels
    scale = px / 22.0                                   # HERSHEY_SIMPLEX: ~22 px tall at scale 1
    thick = max(1, int(round(scale * 2)))
    pad = int(px * 0.35)
    sizes = [cv2.getTextSize(t, font, scale, thick)[0] for t in lines]
    bw = max(s[0] for s in sizes) + 2 * pad
    lh = int(px * 1.35)
    bh = lh * len(lines) + pad
    pos = position if position in _CORNERS else "top-left"
    x0 = pad if "left" in pos else w - bw - pad
    y0 = pad if "top" in pos else h - bh - pad
    x0, y0 = max(0, x0), max(0, y0)
    roi = img[y0:y0 + bh, x0:x0 + bw]
    roi[...] = (roi * 0.35).astype(img.dtype)          # darkened box: readable on bright wells
    white = 255 if img.ndim == 2 else (255, 255, 255)
    for i, t in enumerate(lines):
        cv2.putText(img, t, (x0 + pad, y0 + lh * (i + 1) - int(px * 0.2)), font, scale, white, thick, cv2.LINE_AA)
    return img


def to8(img: np.ndarray, hi: Optional[float] = None) -> np.ndarray:
    if img.dtype == np.uint8:
        return img
    f = img.astype(np.float32)
    if hi is None:
        hi = float(np.percentile(f, 99.8)) if f.size else 1.0
    return np.clip(f * (255.0 / max(hi, 1e-6)), 0, 255).astype(np.uint8)


def save_stamped(run_dir: Path, exp: ExperimentSettings, elapsed_s: float, clock: Optional[dt.datetime],
                 max_px: int = 2048) -> int:
    """JPEG copy of every stitched well with the time stamp: stitched/stamped/<well>.jpg."""
    n = 0
    for img_path, ch in _stitched_images(Path(run_dir) / "stitched"):
        well = img_path.stem
        try:
            parse_well_name(well)
        except ValueError:
            continue
        img = to8(load_image(img_path))
        s = min(1.0, max_px / max(img.shape[:2]))
        if s < 1.0:
            img = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        img = draw_stamp(img.copy(), stamp_lines(exp, well, elapsed_s, clock), exp.stamp_position, exp.stamp_size_pct)
        out = img_path.parent / "stamped"
        out.mkdir(exist_ok=True)
        cv2.imwrite(str(out / f"{well}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
        n += 1
    return n


def _stitched_images(stitched: Path):
    """(path, channel name or '') of every stitched well image in a stitched/ folder."""
    if not stitched.is_dir():
        return
    for p in sorted(stitched.iterdir()):
        if p.is_file() and p.suffix.lower() in (".tif", ".tiff", ".png") and not p.stem.endswith("_channels") \
                and p.stem != "overview":
            yield p, ""
        elif p.is_dir() and p.name != "stamped":
            for q in sorted(p.iterdir()):
                if q.is_file() and q.suffix.lower() in (".tif", ".tiff", ".png") and q.stem != "overview":
                    yield q, p.name


# ------------------------------------------------------------------ videos
class _Writer:
    def __init__(self, path: Path, fps: float, size: Tuple[int, int], fmt: str):
        self.path = path
        self.size = size
        fourcc, ext = ("MJPG", ".avi") if fmt == "avi" else ("mp4v", ".mp4")
        self.w = cv2.VideoWriter(str(path.with_suffix(ext)), cv2.VideoWriter_fourcc(*fourcc), fps, size)
        if not self.w.isOpened() and fmt != "avi":          # no mp4 encoder: fall back to MJPG/AVI
            log.warning("mp4 encoder not available, writing AVI (MJPG) instead")
            self.w = cv2.VideoWriter(str(path.with_suffix(".avi")), cv2.VideoWriter_fourcc(*"MJPG"), fps, size)
            ext = ".avi"
        if not self.w.isOpened():
            raise IOError(f"Cannot create video {path.with_suffix(ext)}")
        self.file = path.with_suffix(ext)

    def write(self, bgr: np.ndarray):
        if bgr.shape[1] != self.size[0] or bgr.shape[0] != self.size[1]:
            bgr = cv2.resize(bgr, self.size, interpolation=cv2.INTER_AREA)
        self.w.write(bgr)

    def close(self):
        self.w.release()


def _even(n: int) -> int:
    return max(2, n + (n % 2))


def make_videos(exp_dir: str | Path, exp: Optional[ExperimentSettings] = None,
                progress: Optional[Callable[[int, int, str], None]] = None,
                cancel: Optional[threading.Event] = None) -> List[Path]:
    """Build a time-lapse video of every well and of the whole plate from the stitched images of
    all time points. exp: settings to use (well names, stamp, video options); default: the ones
    saved in experiment.json."""
    exp_dir = Path(exp_dir)
    elog = ExperimentLog(exp_dir)
    if exp is None:
        exp = ExperimentSettings.from_dict(elog.doc.get("settings", {}))
    tps = [tp for tp in elog.timepoints if (exp_dir / tp["dir"] / "stitched").is_dir()]
    if not tps:
        raise FileNotFoundError(f"No stitched time points in {exp_dir}")
    project, _, _ = read_manifest(exp_dir / tps[0]["dir"])
    plate = project.plate

    # which wells / channels exist (union over all time points)
    wells_by_ch: Dict[str, set] = {}
    for tp in tps:
        for p, ch in _stitched_images(exp_dir / tp["dir"] / "stitched"):
            try:
                parse_well_name(p.stem)
            except ValueError:
                continue
            wells_by_ch.setdefault(ch, set()).add(p.stem)
    out_files: List[Path] = []
    vroot = exp_dir / "videos"
    total = len(tps) * len(wells_by_ch)
    step = 0
    for ch, wells in sorted(wells_by_ch.items()):
        vdir = vroot / ch if ch else vroot
        vdir.mkdir(parents=True, exist_ok=True)
        wl = sorted(wells, key=lambda w: parse_well_name(w))
        rc = {w: parse_well_name(w) for w in wl}
        r0, c0 = min(r for r, _ in rc.values()), min(c for _, c in rc.values())
        nr = max(r for r, _ in rc.values()) - r0 + 1
        nc = max(c for _, c in rc.values()) - c0 + 1
        S = _even(exp.video_plate_px)
        bar = max(24, S // 6)
        plate_size = (_even(nc * S), _even(nr * S + bar))
        V = _even(exp.video_well_px)
        writers: Dict[str, _Writer] = {}
        plate_w = None
        scale_hi: Dict[str, float] = {}       # fixed 16-bit display range per well (no flicker)
        try:
            if exp.video_per_well:
                for w in wl:
                    label = exp.label(w)
                    fname = w if label == w else f"{w}_{safe_name(label)}"
                    writers[w] = _Writer(vdir / fname, exp.video_fps, (V, V), exp.video_format)
            if exp.video_plate:
                plate_w = _Writer(vdir / "plate", exp.video_fps, plate_size, exp.video_format)
            t0 = _parse_time(tps[0].get("start"))
            for tp in tps:
                if cancel is not None and cancel.is_set():
                    break
                folder = exp_dir / tp["dir"] / "stitched" / ch if ch else exp_dir / tp["dir"] / "stitched"
                clock = _parse_time(tp.get("start"))
                elapsed = tp.get("elapsed_s", (clock - t0).total_seconds() if clock and t0 else 0.0)
                plate_img = np.full((plate_size[1], plate_size[0]), 30, np.uint8)
                for w in wl:
                    img = _read_well(folder, w)
                    if img is None:
                        small = np.zeros((V, V), np.uint8)
                        cv2.putText(small, "missing", (V // 4, V // 2), cv2.FONT_HERSHEY_SIMPLEX, V / 400, 128, 2)
                    else:
                        if img.dtype != np.uint8 and w not in scale_hi:
                            scale_hi[w] = float(np.percentile(img, 99.8))
                        small = cv2.resize(to8(img, scale_hi.get(w)), (V, V), interpolation=cv2.INTER_AREA)
                    if w in writers:
                        frame = cv2.cvtColor(small, cv2.COLOR_GRAY2BGR)
                        draw_stamp(frame, stamp_lines(exp, w, elapsed, clock), exp.stamp_position,
                                   exp.stamp_size_pct)
                        writers[w].write(frame)
                    if plate_w is not None:
                        r, c = rc[w]
                        th = cv2.resize(small, (S, S), interpolation=cv2.INTER_AREA)
                        name = exp.label(w) if exp.stamp_name else w
                        draw_stamp(th, [name], "top-left", 9.0)
                        y, x = bar + (r - r0) * S, (c - c0) * S
                        plate_img[y:y + S, x:x + S] = th
                if plate_w is not None:
                    txt = []
                    if exp.stamp_elapsed:
                        txt.append(format_elapsed(elapsed))
                    if exp.stamp_clock and clock is not None:
                        txt.append(clock.strftime("%Y-%m-%d %H:%M"))
                    title = "   ".join(txt + [elog.doc.get("name", "")]).strip()
                    _fit_text(plate_img, title, bar)
                    plate_w.write(cv2.cvtColor(plate_img, cv2.COLOR_GRAY2BGR))
                step += 1
                if progress:
                    progress(step, total, f"time point {tp['index']}{' ' + ch if ch else ''}")
        finally:
            for wr in writers.values():
                wr.close()
                out_files.append(wr.file)
            if plate_w is not None:
                plate_w.close()
                out_files.append(plate_w.file)
    log.info("Videos written to %s (%d files, %d time points)", vroot, len(out_files), len(tps))
    return out_files


def _fit_text(img: np.ndarray, text: str, bar: int):
    """Write text into the top bar, as large as fits the bar height and the image width."""
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = bar / 40.0
    thick = max(1, bar // 20)
    tw = cv2.getTextSize(text, font, scale, thick)[0][0]
    if tw > img.shape[1] - 16:
        scale *= (img.shape[1] - 16) / tw
        thick = max(1, int(thick * scale * 40 / bar))
    cv2.putText(img, text, (8, int(bar * 0.72)), font, scale, 255, thick, cv2.LINE_AA)


def _read_well(folder: Path, well: str) -> Optional[np.ndarray]:
    for ext in (".tif", ".tiff", ".png"):
        p = folder / f"{well}{ext}"
        if p.exists():
            try:
                return load_image(p)
            except Exception as e:
                log.warning("Cannot read %s: %s", p, e)
                return None
    return None


def _parse_time(s) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except ValueError:
        return None
