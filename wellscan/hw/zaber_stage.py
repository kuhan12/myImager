"""Zaber XY stage (X-ASR100B120B-SE03D12 on an X-series controller) via the
Zaber Motion Library (ASCII protocol).

Stand-alone operation
---------------------
The scan positions are stored in a *stream buffer* on the controller.  When
armed, the controller executes the buffer autonomously, paced by an MCU over
digital IO (no PC needed during the run):

    set DO[ready] = 0, DO[done] = 0
    for every position:                 (4-phase handshake)
        wait   DI[step] == 1            MCU: "move to next position"
        line   abs X Y                  coordinated XY move
        wait   settle_ms
        set    DO[ready] = 1            -> MCU triggers the camera
        wait   DI[step] == 0            MCU: "image taken"
        set    DO[ready] = 0            acknowledge -> MCU may request the next one
    (optional) move to park position
    set DO[done] = 1

Stream actions execute in order, so DO[ready] goes high only after the move
and settle time have completed.

NOTE: stream buffers live in controller RAM - re-program after a power cycle
(GUI "Program" button or `wellscan-cli program project.json`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from ..core.project import FilterWheelSettings, ZaberSettings
from ..core.scan import Frame, ScanPoint

log = logging.getLogger(__name__)

# zaber-motion (and its native core DLL) is loaded only when it is needed, so the GUI starts
# even if the library cannot be loaded on this PC.
_zaber_loaded = False


def load_zaber():
    """Import zaber-motion on first use and publish its names in this module."""
    global _zaber_loaded
    if _zaber_loaded:
        return
    try:
        from zaber_motion import Library, Measurement, Units
        from zaber_motion.ascii import (Connection, DigitalOutputAction, IoPortType,
                                        TriggerAction, TriggerCondition)
    except Exception as e:  # pragma: no cover - depends on the installation
        raise RuntimeError(f"The Zaber Motion Library could not be loaded: {type(e).__name__}: {e}\n"
                           "Reinstall it with: pip install --force-reinstall zaber-motion") from e
    globals().update(Library=Library, Measurement=Measurement, Units=Units, Connection=Connection,
                     DigitalOutputAction=DigitalOutputAction, IoPortType=IoPortType,
                     TriggerAction=TriggerAction, TriggerCondition=TriggerCondition)
    _zaber_loaded = True


MM = "mm"


def list_serial_ports() -> List[str]:
    try:
        from serial.tools import list_ports
        return [p.device for p in list_ports.comports()]
    except Exception:
        import glob
        import sys
        if sys.platform.startswith("win"):
            return [f"COM{i}" for i in range(1, 33)]
        return sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))


# ------------------------------------------------------------------ program model
# The stored sequence is first built as a list of abstract operations; the same list is
# executed on the controller, rendered as a readable listing and counted.
#   ("speed", "xy"|"wheel")  ("accel",)  ("wait_di", on)  ("xy", x_mm, y_mm)
#   ("wheel", angle_deg, filter_index)  ("wait_ms", ms)  ("do", channel, on)  ("comment", text)

def build_ops(points: List[ScanPoint], cfg: ZaberSettings, frames: Optional[List[Frame]] = None,
              wheel: Optional[FilterWheelSettings] = None) -> list:
    in_stream_wheel = wheel is not None and wheel.mode == "per_position"
    by_index = {p.index: p for p in points}
    if frames is None or not in_stream_wheel:
        frames = [Frame(p.index, p.index, 0, "", 1) for p in points]
    ops: list = [("speed", "xy"), ("accel",), ("do", cfg.do_ready, False)]
    if cfg.do_done:
        ops.append(("do", cfg.do_done, False))
    cur_point, cur_filter, speed = None, None, "xy"
    for f in frames:
        p = by_index[f.point]
        tag = f" {f.channel_name}" if f.channel_name else ""
        ops.append(("comment", f"frame {f.index}: point {p.index} {p.well} r{p.tile_row} c{p.tile_col}{tag}"))
        ops.append(("wait_di", True))
        moved_xy = p.index != cur_point
        moved_w = in_stream_wheel and f.filter_index != cur_filter
        if moved_xy:
            if speed != "xy":
                ops.append(("speed", "xy")); speed = "xy"
            ops.append(("xy", p.stage_x, p.stage_y))
            cur_point = p.index
        if moved_w:
            ops.append(("speed", "wheel")); speed = "wheel"
            angle = wheel.angle_offset_deg + (f.filter_index - 1) * wheel.index_dist_deg
            ops.append(("wheel", angle, f.filter_index))
            cur_filter = f.filter_index
        settle = max(cfg.settle_ms if moved_xy else 0.0, wheel.settle_ms if moved_w else 0.0)
        if settle > 0:
            ops.append(("wait_ms", settle))
        ops += [("do", cfg.do_ready, True), ("wait_di", False), ("do", cfg.do_ready, False)]
    if cfg.park_after:
        if speed != "xy":
            ops.append(("speed", "xy"))
        ops.append(("xy", cfg.park_x, cfg.park_y))
    if cfg.do_done:
        ops.append(("do", cfg.do_done, True))
    return ops


def stream_command_count(n_points: int, cfg: ZaberSettings, ops: Optional[list] = None) -> int:
    """Number of commands stored in the stream buffer."""
    if ops is not None:
        return sum(1 for o in ops if o[0] != "comment")
    per = 5 + (1 if cfg.settle_ms > 0 else 0)
    return 2 + n_points * per + (1 if cfg.park_after else 0) + (2 if cfg.do_done else 1)


def describe_program(points: List[ScanPoint], cfg: ZaberSettings, frames: Optional[List[Frame]] = None,
                     wheel: Optional[FilterWheelSettings] = None) -> str:
    """Human-readable listing of what program_sequence() stores (for review/export)."""
    in_stream_wheel = wheel is not None and wheel.mode == "per_position"
    axes = f"{cfg.axis_x} {cfg.axis_y}" + (f" {wheel.axis}" if in_stream_wheel else "")
    L = [f"# stream {cfg.stream_number} -> buffer {cfg.buffer_number}, axes {axes}",
         f"stream setup store buffer {cfg.buffer_number} axes {axes}"]
    for o in build_ops(points, cfg, frames, wheel):
        k = o[0]
        if k == "comment":
            L.append(f"# {o[1]}")
        elif k == "speed":
            L.append(f"set maxspeed {cfg.speed_mm_s:g} mm/s" if o[1] == "xy"
                     else f"set maxspeed {wheel.speed_deg_s:g} deg/s (wheel)")
        elif k == "accel":
            L.append(f"set tangential accel {cfg.accel_mm_s2:g} mm/s^2")
        elif k == "wait_di":
            L.append(f"wait io di {cfg.di_step} == {int(o[1])}")
        elif k == "xy":
            L.append(f"line abs X {o[1]:.4f} Y {o[2]:.4f} mm")
        elif k == "wheel":
            L.append(f"line abs wheel {o[1]:.3f} deg   # filter {o[2]}")
        elif k == "wait_ms":
            L.append(f"wait {o[1]:g} ms")
        elif k == "do":
            L.append(f"io set do {o[1]} {int(o[2])}")
    L.append("stream disable")
    return "\n".join(L)


class ZaberStage:
    def __init__(self):
        self.conn = None
        self.device = None
        self.cfg: Optional[ZaberSettings] = None

    # ------------------------------------------------------------ connection
    @property
    def connected(self) -> bool:
        return self.device is not None

    def connect(self, cfg: ZaberSettings) -> str:
        load_zaber()
        self.disconnect()
        self.cfg = cfg
        try:   # cache the Zaber device database locally -> works offline after the first connection
            Library.enable_device_db_store()
        except Exception:
            pass
        self.conn = Connection.open_serial_port(cfg.port, baud_rate=cfg.baud)
        devices = self.conn.detect_devices()
        if not devices:
            raise RuntimeError("No Zaber devices found on " + cfg.port)
        match = [d for d in devices if d.device_address == cfg.device_address]
        self.device = match[0] if match else devices[0]
        d = self.device
        info = (f"{d.name} (SN {d.serial_number}, addr {d.device_address}, FW {d.firmware_version}, "
                f"{d.axis_count} axes)")
        log.info("Connected: %s", info)
        return info

    def disconnect(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None
        self.device = None

    def axes(self):
        return self.device.get_axis(self.cfg.axis_x), self.device.get_axis(self.cfg.axis_y)

    # ---------------------------------------------------------------- motion
    def travel_limits(self) -> Tuple[Tuple[float, float], Tuple[float, float]]:
        ax, ay = self.axes()
        lx = (ax.settings.get("limit.min", MM), ax.settings.get("limit.max", MM))
        ly = (ay.settings.get("limit.min", MM), ay.settings.get("limit.max", MM))
        return lx, ly

    def home(self, wait=True):
        self.device.all_axes.home(wait_until_idle=wait)

    def is_homed(self) -> bool:
        ax, ay = self.axes()
        return ax.is_homed() and ay.is_homed()

    def position(self) -> Tuple[float, float]:
        ax, ay = self.axes()
        return ax.get_position(MM), ay.get_position(MM)

    def move_abs(self, x: float, y: float, wait=True):
        ax, ay = self.axes()
        ax.move_absolute(x, MM, wait_until_idle=False)
        ay.move_absolute(y, MM, wait_until_idle=False)
        if wait:
            ax.wait_until_idle()
            ay.wait_until_idle()

    def move_rel(self, dx: float, dy: float, wait=True):
        ax, ay = self.axes()
        if dx:
            ax.move_relative(dx, MM, wait_until_idle=False)
        if dy:
            ay.move_relative(dy, MM, wait_until_idle=False)
        if wait:
            ax.wait_until_idle()
            ay.wait_until_idle()

    def stop(self):
        if self.device is None:
            return
        try:
            self._stream().disable()
        except Exception:
            pass
        self.device.all_axes.stop(wait_until_idle=False)

    def is_busy(self) -> bool:
        return self.device.all_axes.is_busy()

    # -------------------------------------------------------------------- IO
    def io_state(self):
        io = self.device.io
        try:
            return io.get_all_digital_inputs(), io.get_all_digital_outputs()
        except Exception:
            return [], []

    def set_do(self, ch: int, on: bool):
        self.device.io.set_digital_output(ch, DigitalOutputAction.ON if on else DigitalOutputAction.OFF)

    # ---------------------------------------------------------------- stream
    def _stream(self):
        return self.device.streams.get_stream(self.cfg.stream_number)

    def _buffer(self):
        return self.device.streams.get_buffer(self.cfg.buffer_number)

    def program_sequence(self, points: List[ScanPoint],
                         progress: Callable[[int, int], None] | None = None,
                         frames: Optional[List[Frame]] = None,
                         wheel: Optional[FilterWheelSettings] = None) -> int:
        """Store the handshake sequence in the controller's stream buffer.

        With wheel.mode == "per_position" the filter wheel must be an axis of this
        controller; the stream then also moves the wheel between frames."""
        load_zaber()
        cfg = self.cfg
        if not points:
            raise ValueError("No scan points")
        in_stream_wheel = wheel is not None and wheel.mode == "per_position"
        ops = build_ops(points, cfg, frames, wheel)
        stream, buf = self._stream(), self._buffer()
        try:
            stream.disable()
        except Exception:
            pass
        buf.erase()
        ax_x = self.device.get_axis(cfg.axis_x)
        if in_stream_wheel:
            if wheel.axis in (cfg.axis_x, cfg.axis_y):
                raise ValueError("Filter wheel axis must differ from the X and Y axes")
            stream.setup_store(buf, cfg.axis_x, cfg.axis_y, wheel.axis)
            ax_w = self.device.get_axis(wheel.axis)
            wheel_speed = ax_w.settings.convert_to_native_units("maxspeed", wheel.speed_deg_s, "deg/s")
        else:
            stream.setup_store(buf, cfg.axis_x, cfg.axis_y)
        # speeds are set in native units: a stream mixing mm and degree axes has no common unit
        xy_speed = ax_x.settings.convert_to_native_units("maxspeed", cfg.speed_mm_s, "mm/s")
        xy_accel = ax_x.settings.convert_to_native_units("accel", cfg.accel_mm_s2, "mm/s^2")
        mm, deg = Units.LENGTH_MILLIMETRES, Units.ANGLE_DEGREES
        n_wait = sum(1 for o in ops if o[0] == "wait_di" and o[1])
        done = 0
        try:
            io = stream.io
            for o in ops:
                k = o[0]
                if k == "speed":
                    stream.set_max_speed(xy_speed if o[1] == "xy" else wheel_speed, Units.NATIVE)
                elif k == "accel":
                    stream.set_max_tangential_acceleration(xy_accel, Units.NATIVE)
                elif k == "wait_di":
                    io.wait_digital_input(cfg.di_step, o[1])
                    if o[1]:
                        done += 1
                        if progress and (done % 10 == 0 or done == n_wait):
                            progress(done, n_wait)
                elif k == "xy":
                    stream.line_absolute_on([0, 1], [Measurement(o[1], mm), Measurement(o[2], mm)])
                elif k == "wheel":
                    stream.line_absolute_on([2], [Measurement(o[1], deg)])
                elif k == "wait_ms":
                    stream.wait(o[1], "ms")
                elif k == "do":
                    io.set_digital_output(o[1], DigitalOutputAction.ON if o[2] else DigitalOutputAction.OFF)
        finally:
            stream.disable()
        n = stream_command_count(len(points), cfg, ops)
        log.info("Stored %d frames at %d positions (%d stream commands) in buffer %d",
                 n_wait, len(points), n, cfg.buffer_number)
        return n

    def arm(self, wheel: Optional[FilterWheelSettings] = None):
        """Start executing the stored sequence; the controller now waits for the MCU."""
        cfg = self.cfg
        stream = self._stream()
        try:
            stream.disable()
        except Exception:
            pass
        self.device.io.set_digital_output(cfg.do_ready, DigitalOutputAction.OFF)
        if cfg.do_done:
            self.device.io.set_digital_output(cfg.do_done, DigitalOutputAction.OFF)
        if wheel is not None and wheel.mode == "per_position":
            stream.setup_live(cfg.axis_x, cfg.axis_y, wheel.axis)
        else:
            stream.setup_live(cfg.axis_x, cfg.axis_y)
        stream.call(self._buffer())
        log.info("Sequence armed - waiting for MCU on DI%d", cfg.di_step)

    def stream_busy(self) -> bool:
        try:
            return self._stream().is_busy()
        except Exception:
            return False

    def setup_arm_trigger(self, wheel: Optional[FilterWheelSettings] = None):
        """EXPERIMENTAL: let a rising edge on DI[arm_trigger_di] (re)start the
        stored sequence without the PC.  Uses device triggers; verify on your
        firmware in Zaber Launcher before relying on it."""
        cfg = self.cfg
        trig = self.device.triggers.get_trigger(cfg.trigger_number)
        trig.disable()
        trig.fire_when_io(IoPortType.DIGITAL_INPUT, cfg.arm_trigger_di, TriggerCondition.EQ, 1)
        axes = f"{cfg.axis_x} {cfg.axis_y}" + (f" {wheel.axis}" if wheel and wheel.mode == "per_position" else "")
        trig.on_fire(TriggerAction.A, 0, f"stream {cfg.stream_number} setup live {axes}")
        trig.on_fire(TriggerAction.B, 0, f"stream {cfg.stream_number} call {cfg.buffer_number}")
        trig.enable(0)
        log.info("Trigger %d: DI%d rising -> run buffer %d", cfg.trigger_number,
                 cfg.arm_trigger_di, cfg.buffer_number)

    def clear_arm_trigger(self):
        trig = self.device.triggers.get_trigger(self.cfg.trigger_number)
        trig.disable()
