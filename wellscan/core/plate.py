"""Microplate geometry (ANSI/SLAS 1-2004 ... 4-2004 footprint and well positions).

Plate coordinate system (all values in millimetres):
    origin  = top-left outer corner of the plate, A1 at the top-left
    +x      = towards increasing column number (1, 2, 3 ...)
    +y      = towards increasing row letter   (A, B, C ...)
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field
from typing import Dict, List, Tuple


@dataclass
class PlateDef:
    name: str = "96-well (SBS)"
    rows: int = 8
    cols: int = 12
    pitch_x: float = 9.0          # column-to-column distance (mm)
    pitch_y: float = 9.0          # row-to-row distance (mm)
    a1_x: float = 14.38           # plate left edge -> A1 centre (mm)
    a1_y: float = 11.24           # plate top edge  -> A1 centre (mm)
    well_shape: str = "round"     # "round" | "square"
    well_size: float = 6.4        # diameter (round) or side length (square) at imaging plane (mm)
    length: float = 127.76        # plate outer length along x (mm)
    width: float = 85.48          # plate outer width  along y (mm)

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "PlateDef":
        known = {k: d[k] for k in PlateDef.__dataclass_fields__ if k in d}
        return PlateDef(**known)

    # ------------------------------------------------------------------ wells
    def well_center(self, row: int, col: int) -> Tuple[float, float]:
        """Centre of well (row, col) in plate coordinates, 0-based indices."""
        return (self.a1_x + col * self.pitch_x, self.a1_y + row * self.pitch_y)

    def all_wells(self) -> List[Tuple[int, int]]:
        return [(r, c) for r in range(self.rows) for c in range(self.cols)]

    def contains(self, row: int, col: int, x: float, y: float) -> bool:
        """True if plate point (x, y) lies inside well (row, col)."""
        cx, cy = self.well_center(row, col)
        h = self.well_size / 2.0
        if self.well_shape == "round":
            return (x - cx) ** 2 + (y - cy) ** 2 <= h * h
        return abs(x - cx) <= h and abs(y - cy) <= h


def row_label(row: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA (1536-well plates use AA..AF)."""
    s = ""
    n = row
    while True:
        s = chr(ord("A") + n % 26) + s
        n = n // 26 - 1
        if n < 0:
            return s


def well_name(row: int, col: int) -> str:
    return f"{row_label(row)}{col + 1}"


def parse_well_name(name: str) -> Tuple[int, int]:
    name = name.strip().upper()
    i = 0
    while i < len(name) and name[i].isalpha():
        i += 1
    letters, digits = name[:i], name[i:]
    if not letters or not digits:
        raise ValueError(f"Invalid well name: {name!r}")
    row = 0
    for ch in letters:
        row = row * 26 + (ord(ch) - ord("A") + 1)
    return row - 1, int(digits) - 1


# Nominal SBS values. Well size is the imaging (bottom) size and varies by
# manufacturer -> always check the plate drawing and adjust in the GUI.
PRESETS: Dict[str, PlateDef] = {
    "96-well (SBS)": PlateDef("96-well (SBS)", 8, 12, 9.0, 9.0, 14.38, 11.24, "round", 6.4),
    "384-well (SBS)": PlateDef("384-well (SBS)", 16, 24, 4.5, 4.5, 12.13, 8.99, "square", 3.6),
    "24-well (SBS)": PlateDef("24-well (SBS)", 4, 6, 19.3, 19.3, 17.05, 13.67, "round", 15.6),
    "48-well (SBS)": PlateDef("48-well (SBS)", 6, 8, 13.0, 13.0, 18.16, 10.08, "round", 10.5),
    "1536-well (SBS)": PlateDef("1536-well (SBS)", 32, 48, 2.25, 2.25, 11.005, 7.865, "square", 1.53),
}
