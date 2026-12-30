"""Zaber Z (focus) stage on its own controller / serial port.

The XY sequence runs on the XY controller from the MCU; the Z stage is not part of it. The PC
moves Z to the focus position (plus the channel's offset) before every scan / pass / time point.
"""
from __future__ import annotations

import logging
import time
from typing import Optional, Tuple

from ..core.project import FocusSettings
from .filter_wheel import pick_device

log = logging.getLogger(__name__)
MM = "mm"


class ZaberFocus:
    def __init__(self):
        self.conn = None
        self.axis = None
        self.cfg: Optional[FocusSettings] = None

    @property
    def connected(self) -> bool:
        return self.axis is not None

    def connect(self, cfg: FocusSettings) -> str:
        from .zaber_stage import load_zaber
        load_zaber()
        from zaber_motion.ascii import Connection
        self.disconnect()
        if not cfg.port:
            raise ValueError("Select the serial port of the Z stage")
        self.cfg = cfg
        self.conn = Connection.open_serial_port(cfg.port, baud_rate=cfg.baud)
        try:
            device = pick_device(self.conn.detect_devices(), cfg.device_address, cfg.port, "Z stage")
            self.axis = device.get_axis(cfg.axis)
        except Exception:
            self.disconnect()
            raise
        info = f"{device.name} (addr {device.device_address}, axis {cfg.axis}) on {cfg.port}"
        log.info("Z stage: %s", info)
        return info

    def disconnect(self):
        self.axis = None
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None

    # ------------------------------------------------------------------ motion
    def _clamp(self, z: float) -> float:
        c = self.cfg
        if c is not None and c.max_mm > c.min_mm and not (c.min_mm - 1e-6 <= z <= c.max_mm + 1e-6):
            raise ValueError(f"Z {z:.4f} mm is outside the Z limits {c.min_mm:g}..{c.max_mm:g} mm")
        return z

    def position(self) -> float:
        return self.axis.get_position(MM)

    def is_homed(self) -> bool:
        return self.axis.is_homed()

    def home(self):
        self.axis.home()

    def move_abs(self, z: float, wait: bool = True):
        self.axis.move_absolute(self._clamp(z), MM, wait_until_idle=wait)

    def move_rel(self, dz: float, wait: bool = True):
        self.move_abs(self.position() + dz, wait)

    def move_settled(self, z: float):
        self.move_abs(z)
        if self.cfg is not None and self.cfg.settle_ms > 0:
            time.sleep(self.cfg.settle_ms / 1000.0)

    def stop(self):
        if self.axis is not None:
            self.axis.stop(wait_until_idle=False)

    def travel_limits(self) -> Tuple[float, float]:
        s = self.axis.settings
        return s.get("limit.min", MM), s.get("limit.max", MM)

    def go_focus(self, offset_um: float = 0.0, z: Optional[float] = None):
        """Move to the focus position (or z) + offset, approaching from below, and wait for the settle time."""
        z = (self.cfg.focus_mm if z is None else z) + offset_um / 1000.0
        try:
            if self.position() > z:
                self.move_abs(z - self.cfg.af_backlash_um / 1000.0)
        except ValueError:
            pass
        self.move_abs(z)
        if self.cfg.settle_ms > 0:
            time.sleep(self.cfg.settle_ms / 1000.0)
        log.info("Z at focus %.4f mm%s", z, f" (offset {offset_um:+.1f} µm)" if offset_um else "")
