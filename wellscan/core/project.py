"""Project file (JSON): every setting the GUI edits, saved/loaded as one document."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List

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
    z_offset_um: float = 0.0       # focus offset of this channel relative to the focus position


@dataclass
class FocusSettings:
    """Zaber Z (focus) stage on its own controller / USB port."""
    enabled: bool = False
    port: str = ""
    baud: int = 115200
    device_address: int = 1        # ignored when the port has exactly one device
    axis: int = 1
    focus_mm: float = 0.0          # focus position used for scans
    min_mm: float = 0.0            # soft limits: the app never moves Z outside these
    max_mm: float = 10.0
    move_before_scan: bool = True  # move to focus before every scan / time point
    channel_offsets: bool = True   # add each channel's Z offset (one-pass-per-channel mode)
    settle_ms: float = 100.0       # wait after a Z move
    # autofocus (Z sweep with a sharpness metric)
    af_range_um: float = 100.0     # search ± this around the current focus
    af_coarse_um: float = 10.0
    af_fine_um: float = 2.0
    af_metric: str = "laplacian"   # laplacian | tenengrad | brenner | normvar
    af_roi_pct: float = 50.0       # central part of the image that is scored
    af_backlash_um: float = 20.0   # every sweep approaches from below by this much
    af_timepoint: bool = False     # time-lapse: autofocus before every time point
    af_well: str = ""              # well used for that ("" = first scanned well)
    af_timepoint_range_um: float = 30.0
    # focus map: autofocus at a few wells -> plane z(x, y) over the plate
    map_wells: str = ""            # "" = 4 corners + centre
    focus_map: List[dict] = field(default_factory=list)
    use_map: bool = False          # PC-paced runs: Z per well from the map; MCU runs: map at the scan centre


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
class ExperimentSettings:
    """Time-lapse: the whole scan is repeated every interval_min for duration_h."""
    name: str = ""                    # experiment folder name ("" = date/time)
    interval_min: float = 30.0        # start-to-start time between time points
    duration_h: float = 24.0          # total length; time points = duration / interval + 1
    start_delay_min: float = 0.0      # wait before the first time point
    trigger: str = "mcu_serial"       # mcu_serial: PC sends 'S' to the MCU | manual: START button
                                      # | simulate: PC moves the stage and fires software triggers
    mcu_port: str = ""
    mcu_baud: int = 115200
    stitch_each: bool = True          # stitch every time point as soon as it is acquired
    delete_tiles: bool = False        # delete the raw tiles once a time point stitched successfully
    stamp_elapsed: bool = True        # time stamp "T+hh:mm" on videos / stamped images
    stamp_clock: bool = False         # date + clock time of the time point
    stamp_name: bool = True           # well name (or location)
    stamp_position: str = "top-left"  # top-left | top-right | bottom-left | bottom-right
    stamp_size_pct: float = 4.0       # text height in % of the image height
    save_stamped: bool = False        # also save a time-stamped JPEG of every well per time point
    make_videos: bool = True          # create videos when the experiment ends
    video_fps: float = 10.0
    video_well_px: int = 720          # per-well video frame size
    video_plate_px: int = 200         # size of one well in the whole-plate video
    video_per_well: bool = True
    video_plate: bool = True
    video_format: str = "mp4"         # mp4 (mp4v) | avi (MJPG)
    well_names: Dict[str, str] = field(default_factory=dict)   # "A1" -> "control 1"

    def n_timepoints(self) -> int:
        if self.interval_min <= 0:
            return 1
        return int(self.duration_h * 60.0 / self.interval_min + 1e-9) + 1

    def label(self, well: str) -> str:
        return (self.well_names.get(well) or "").strip() or well

    @staticmethod
    def from_dict(d: dict) -> "ExperimentSettings":
        d = dict(d or {})
        names = {str(k).upper(): str(v) for k, v in (d.pop("well_names", None) or {}).items() if str(v).strip()}
        e = _load(ExperimentSettings, d)
        e.well_names = names
        return e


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
    experiment: ExperimentSettings = field(default_factory=ExperimentSettings)
    focus: FocusSettings = field(default_factory=FocusSettings)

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
            "experiment": asdict(self.experiment),
            "focus": asdict(self.focus),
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
            experiment=ExperimentSettings.from_dict(d.get("experiment")),
            focus=_load(FocusSettings, d.get("focus")),
        )

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2))

    @staticmethod
    def load(path: str | Path) -> "Project":
        return Project.from_dict(json.loads(Path(path).read_text()))
