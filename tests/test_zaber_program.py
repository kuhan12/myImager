"""Verify the stream programs (order of handshake commands, wheel moves) with a fake Zaber device."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from zaber_motion.ascii import DigitalOutputAction as D

from wellscan.core.project import Channel, Project
from wellscan.core.scan import build_frames, plan_scan
from wellscan.hw.zaber_stage import ZaberStage, build_ops, describe_program


class Rec:
    def __init__(self, log, name=""):
        self._log, self._name = log, name
    def __getattr__(self, item):
        if item == "io":
            return Rec(self._log, "io.")
        def f(*a, **k):
            self._log.append((self._name + item, a))
        return f


class FakeSettings:
    def convert_to_native_units(self, setting, value, unit):
        return value * 1000.0


class FakeAxis:
    settings = FakeSettings()


class FakeStreams:
    def __init__(self, log): self.log = log
    def get_stream(self, n): return Rec(self.log)
    def get_buffer(self, n): return Rec(self.log, "buffer.")


class FakeDevice:
    def __init__(self, log):
        self.streams = FakeStreams(log)
        self.io = Rec(log, "dev.io.")
    def get_axis(self, n): return FakeAxis()


def _project(wells=("A1",), channels=1, mode="none"):
    proj = Project()
    proj.optics.magnification = 4
    proj.scan.selected = list(wells)
    proj.wheel.mode = mode
    proj.wheel.axis = 3
    proj.wheel.channels = [Channel(f"C{i}", i + 1, 1000 * (i + 1)) for i in range(channels)]
    return proj


def test_program_order_single_channel():
    proj = _project()
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    log = []
    st = ZaberStage(); st.device = FakeDevice(log); st.cfg = proj.zaber
    n = st.program_sequence(pts)
    names = [c[0] for c in log]
    assert names[:3] == ["disable", "buffer.erase", "setup_store"]
    assert len(log[2][1]) == 3                       # buffer + 2 axes
    assert names[-1] == "disable"
    first = names.index("io.wait_digital_input")
    # 4-phase handshake: wait STEP=1, move, settle, READY=1, wait STEP=0, READY=0
    assert names[first:first + 6] == ["io.wait_digital_input", "line_absolute_on", "wait",
                                       "io.set_digital_output", "io.wait_digital_input", "io.set_digital_output"]
    assert names.count("line_absolute_on") == len(pts) + 1    # + park move
    assert log[first][1] == (1, True) and log[first + 4][1] == (1, False)
    assert log[first + 3][1] == (1, D.ON) and log[first + 5][1] == (1, D.OFF)
    assert log[first - 1][0] == "io.set_digital_output" and log[first - 1][1][1] == D.OFF
    txt = describe_program(pts, proj.zaber)
    assert txt.count("line abs") == len(pts) + 1
    assert n == len([o for o in build_ops(pts, proj.zaber) if o[0] != "comment"])


def test_program_per_position_wheel():
    proj = _project(channels=3, mode="per_position")
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    frames = build_frames(pts, proj.wheel)
    assert len(frames) == 3 * len(pts)
    log = []
    st = ZaberStage(); st.device = FakeDevice(log); st.cfg = proj.zaber
    st.program_sequence(pts, frames=frames, wheel=proj.wheel)
    assert len(log[2][1]) == 4                       # buffer + X, Y, wheel axes
    moves = [c for c in log if c[0] == "line_absolute_on"]
    xy = [m for m in moves if m[1][0] == [0, 1]]
    wh = [m for m in moves if m[1][0] == [2]]
    assert len(xy) == len(pts) + 1
    # serpentine channel order: the wheel does not move between the last channel of one
    # position and the first channel of the next -> 2 wheel moves per position (+1 initial)
    assert len(wh) == 1 + 2 * len(pts)
    assert sum(1 for c in log if c[0] == "io.wait_digital_input" and c[1][1] is True) == len(frames)
    # wheel speed is set before wheel moves and XY speed restored before XY moves
    names = [c[0] for c in log]
    i = names.index("line_absolute_on", names.index("line_absolute_on") + 1)  # first wheel move
    assert names[i - 1] == "set_max_speed"
    proj.wheel.channel_order = "cyclic"
    ops = build_ops(pts, proj.zaber, build_frames(pts, proj.wheel), proj.wheel)
    assert sum(1 for o in ops if o[0] == "wheel") == 3 * len(pts)
    assert "filter 3" in describe_program(pts, proj.zaber, frames, proj.wheel)


def test_per_pass_program_has_no_wheel():
    proj = _project(channels=2, mode="per_pass")
    pts = plan_scan(proj.plate, proj.optics, proj.scan, proj.calib)
    ops = build_ops(pts, proj.zaber, build_frames(pts, proj.wheel), proj.wheel)
    assert not any(o[0] == "wheel" for o in ops)
    assert sum(1 for o in ops if o[0] == "wait_di" and o[1]) == len(pts)   # XY sequence stored once
