"""Project file (JSON): every setting the GUI edits, saved/loaded as one document."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import List

from .calibration import StageCalibration
from .optics import OpticsDef
from .plate import PlateDef
from .scan import ScanSettings

PROJECT_VERSION = 1


def _load(cls, d):
    d = d or {}
    return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class ZaberSettings:
    port: str = ""
    baud: int = 115200
    device_address: int = 1
    axis_x: int = 1
    axis_y: int = 2
    stream_number: int = 1
    buffer_number: int = 1
    # MCU handshake (Zaber controller digital IO channel numbers, 1-based)
    di_step: int = 1          # MCU -> Zaber: HIGH = "go to next position", LOW = "image taken"
    do_ready: int = 1         # Zaber -> MCU: HIGH = "in position and settled"
    do_done: int = 2          # Zaber -> MCU: HIGH = "sequence finished" (0 = unused)
    settle_ms: float = 50.0
    speed_mm_s: float = 40.0
    accel_mm_s2: float = 400.0
    park_after: bool = True   # move to the park position at the end of the sequence
    park_x: float = 0.0
    park_y: float = 0.0
    arm_trigger_di: int = 0   # >0: DI channel that (re)starts the stored sequence (experimental)
    trigger_number: int = 1


@dataclass
class CameraSettings:
    serial: str = ""
    exposure_us: float = 10000.0
    gain_db: float = 0.0
    pixel_format: str = "Mono8"
    trigger_source: str = "Line1"         # ace 2: Line1 = opto-isolated input
    trigger_activation: str = "RisingEdge"
    trigger_delay_us: float = 0.0
    debounce_us: float = 10.0
    output_line: str = "Line2"            # ace 2: Line2 = opto-isolated output
    output_source: str = "ExposureActive" # tells the MCU when exposure ended ("Off" = unused)
    reverse_x: bool = False
    reverse_y: bool = False
    image_format: str = "tif"             # tif | png
    output_dir: str = ""


@dataclass
class Channel:
    """One imaging channel = one filter wheel position + its camera exposure."""
    name: str = "BF"
    filter_index: int = 1          # wheel position, 1-based (Zaber "move index n")
    exposure_us: float = 10000.0
    gain_db: float = 0.0
    enabled: bool = True
    offset_x_px: float = 0.0       # chromatic / filter-wedge shift applied when stitching
    offset_y_px: float = 0.0


@dataclass
class FilterWheelSettings:
    # "none"         : single channel, no wheel
    # "per_pass"     : wheel on a separate Zaber device; the PC changes the filter and re-arms the
    #                  stored XY sequence once per channel (one plate pass per channel)
    # "per_position" : wheel is an axis of the XY controller; the controller changes filters itself
    #                  and all channels are captured at every position (no PC needed)
    mode: str = "none"
    use_stage_connection: bool = True   # wheel on the same daisy chain / serial port as the stage
    port: str = ""                      # own serial port when use_stage_connection is False
    device_address: int = 2             # per_pass: device address of the wheel
    axis: int = 1                       # per_pass: axis on that device; per_position: axis on XY controller
    index_dist_deg: float = 60.0        # angle between filter positions (6-position wheel = 60)
    angle_offset_deg: float = 0.0       # angle of filter position 1
    speed_deg_s: float = 360.0          # per_position: wheel speed inside the stream
    settle_ms: float = 30.0             # extra settle after a filter change
    channel_order: str = "serpentine"   # per_position: "cyclic" (1,2,3,1,2,3) | "serpentine" (1,2,3,3,2,1)
    pass_timeout_s: float = 120.0       # per_pass: abort if no frame arrives for this long
    channels: List[Channel] = field(default_factory=lambda: [Channel()])

    def active_channels(self) -> List[Channel]:
        if self.mode == "none":
            return [self.channels[0] if self.channels else Channel()]
        return [c for c in self.channels if c.enabled]

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "FilterWheelSettings":
        d = dict(d or {})
        chans = [_load(Channel, c) for c in d.pop("channels", [])] or [Channel()]
        w = _load(FilterWheelSettings, d)
        w.channels = chans
        return w


@dataclass
class StitchSettings:
    refine: bool = True               # phase-correlation refinement of tile positions
    max_shift_px: int = 200           # reject refinement shifts larger than this
    min_response: float = 0.05        # reject weak correlation peaks
    blend: str = "feather"            # feather | none
    output_scale: float = 1.0         # 0.5 -> half resolution output
    mask_round: bool = True           # black out pixels outside round wells
    output_format: str = "tif"        # tif | png
    reference_channel: str = ""       # channel used for registration ("" = first channel)
    register_each_channel: bool = False  # True: register every channel separately (per_pass runs)
    multichannel_tiff: bool = True    # also write <well>_channels.tif (ImageJ hyperstack C,Y,X)


@dataclass
class Project:
    plate: PlateDef = field(default_factory=PlateDef)
    optics: OpticsDef = field(default_factory=OpticsDef)
    scan: ScanSettings = field(default_factory=ScanSettings)
    calib: StageCalibration = field(default_factory=StageCalibration)
    zaber: ZaberSettings = field(default_factory=ZaberSettings)
    camera: CameraSettings = field(default_factory=CameraSettings)
    stitch: StitchSettings = field(default_factory=StitchSettings)
    wheel: FilterWheelSettings = field(default_factory=FilterWheelSettings)

    def to_dict(self) -> dict:
        return {
            "version": PROJECT_VERSION,
            "plate": self.plate.to_dict(),
            "optics": self.optics.to_dict(),
            "scan": self.scan.to_dict(),
            "calib": self.calib.to_dict(),
            "zaber": asdict(self.zaber),
            "camera": asdict(self.camera),
            "stitch": asdict(self.stitch),
            "wheel": self.wheel.to_dict(),
        }

    @staticmethod
    def from_dict(d: dict) -> "Project":
        return Project(
            plate=PlateDef.from_dict(d.get("plate", {})),
            optics=OpticsDef.from_dict(d.get("optics", {})),
            scan=ScanSettings.from_dict(d.get("scan", {})),
            calib=StageCalibration.from_dict(d.get("calib", {})),
            zaber=_load(ZaberSettings, d.get("zaber")),
            camera=_load(CameraSettings, d.get("camera")),
            stitch=_load(StitchSettings, d.get("stitch")),
            wheel=FilterWheelSettings.from_dict(d.get("wheel")),
        )

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2))

    @staticmethod
    def load(path: str | Path) -> "Project":
        return Project.from_dict(json.loads(Path(path).read_text()))
