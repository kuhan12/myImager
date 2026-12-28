"""Zaber filter wheel (e.g. X-FWR series).

Two hardware arrangements are supported:

* separate device (own controller) - on the stage's daisy chain (same serial port) or on its own
  port.  Used in "per_pass" mode: the PC moves the wheel between plate passes.
* axis of the XY controller - used in "per_position" mode: the stored stream moves the wheel
  itself, so filter changes need no PC.  The PC only uses this class for homing / testing.

Filter positions are 1-based, as in Zaber's "move index n" command.
"""
from __future__ import annotations

import logging
from typing import Optional

from ..core.project import FilterWheelSettings

log = logging.getLogger(__name__)


def pick_device(devices, address: int, port: str, what: str):
    """The device with this address; on a port with a single device that device, whatever its address."""
    if not devices:
        raise RuntimeError(f"No Zaber device found on {port}")
    match = [d for d in devices if d.device_address == address]
    if match:
        return match[0]
    if len(devices) == 1:
        log.info("%s: using the only device on %s (address %d, not %d)", what, port,
                 devices[0].device_address, address)
        return devices[0]
    raise RuntimeError(f"No device with address {address} on {port} (found: "
                       f"{', '.join(str(d.device_address) for d in devices)})")


class ZaberFilterWheel:
    def __init__(self):
        self.axis = None
        self._own_conn = None
        self.cfg: Optional[FilterWheelSettings] = None

    @property
    def connected(self) -> bool:
        return self.axis is not None

    def connect(self, cfg: FilterWheelSettings, stage=None) -> str:
        """Attach to the wheel. `stage` is the connected ZaberStage (needed unless the wheel has its own port)."""
        self.disconnect()
        self.cfg = cfg
        if cfg.mode == "per_position":
            if stage is None or not stage.connected:
                raise RuntimeError("Connect the stage first: the wheel is an axis of the XY controller")
            device = stage.device
        elif cfg.use_stage_connection:
            if stage is None or not stage.connected:
                raise RuntimeError("Connect the stage first: the wheel shares its serial connection")
            device = stage.conn.get_device(cfg.device_address)
            device.identify()
        else:
            from .zaber_stage import load_zaber
            load_zaber()
            from zaber_motion.ascii import Connection
            self._own_conn = Connection.open_serial_port(cfg.port)
            device = pick_device(self._own_conn.detect_devices(), cfg.device_address, cfg.port, "filter wheel")
        self.axis = device.get_axis(cfg.axis)
        info = f"{device.name} addr {device.device_address} axis {cfg.axis}"
        try:
            info += f", {self.num_positions()} positions"
        except Exception:
            pass
        log.info("Filter wheel: %s", info)
        return info

    def disconnect(self):
        self.axis = None
        if self._own_conn is not None:
            try:
                self._own_conn.close()
            except Exception:
                pass
        self._own_conn = None

    # ------------------------------------------------------------------ motion
    def home(self):
        self.axis.home()

    def move_to(self, filter_index: int):
        """Move to filter position (1-based) and wait until it is there."""
        self.axis.move_index(int(filter_index))

    def current(self) -> int:
        return self.axis.get_index_position()

    def num_positions(self) -> int:
        return self.axis.get_number_of_index_positions()

    def index_distance_deg(self) -> float:
        """Angle between positions as configured in the device (setting motion.index.dist)."""
        return float(self.axis.settings.get("motion.index.dist", "deg"))
