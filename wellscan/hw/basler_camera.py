"""Basler camera (ace 2 Pro a2A4504-18umPRO, USB3) via pypylon.

Hardware triggering: the MCU drives the camera trigger input (default Line1,
opto-isolated on ace 2) with a rising edge once the stage reports "in
position".  Optionally the camera's ExposureActive signal is routed to an
output line (default Line2) so the MCU knows when it may move the stage again.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, List, Optional, Tuple

import numpy as np

from ..core.project import CameraSettings

log = logging.getLogger(__name__)

# pypylon (and its native pylon DLLs) is loaded only when a camera is searched for or opened,
# so the GUI starts even if the camera driver cannot be loaded on this PC.
pylon = genicam = None
_pylon_error = ""


def load_pylon() -> bool:
    global pylon, genicam, _pylon_error
    if pylon is not None:
        return True
    try:
        from pypylon import genicam as _genicam, pylon as _pylon
    except Exception as e:  # pragma: no cover - depends on the installation
        _pylon_error = f"{type(e).__name__}: {e}"
        return False
    pylon, genicam = _pylon, _genicam
    return True


def _require_pylon():
    if not load_pylon():
        raise RuntimeError("The Basler pylon library could not be loaded: " + _pylon_error +
                           "\nReinstall it with: pip install --force-reinstall pypylon")


FrameCallback = Callable[[np.ndarray, int, int], None]   # (image, frame_no, camera timestamp)


class BaslerCamera:
    def __init__(self):
        self.cam = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.frames = 0
        self.errors = 0

    # ------------------------------------------------------------- discovery
    @staticmethod
    def list_devices() -> List[Tuple[str, str]]:
        _require_pylon()
        out = []
        for d in pylon.TlFactory.GetInstance().EnumerateDevices():
            out.append((f"{d.GetModelName()}  SN {d.GetSerialNumber()}", d.GetSerialNumber()))
        return out

    @property
    def is_open(self) -> bool:
        return self.cam is not None and self.cam.IsOpen()

    def open(self, serial: str = "") -> str:
        _require_pylon()
        self.close()
        tl = pylon.TlFactory.GetInstance()
        if serial:
            di = pylon.DeviceInfo()
            di.SetSerialNumber(serial)
            dev = tl.CreateDevice(di)
        else:
            dev = tl.CreateFirstDevice()
        self.cam = pylon.InstantCamera(dev)
        self.cam.Open()
        info = self.cam.GetDeviceInfo()
        s = f"{info.GetModelName()} SN {info.GetSerialNumber()} ({self.get('Width')}x{self.get('Height')})"
        log.info("Camera opened: %s", s)
        return s

    def close(self):
        self.stop()
        if self.cam is not None:
            try:
                self.cam.Close()
                self.cam.DestroyDevice()
            except Exception:
                pass
        self.cam = None

    # ---------------------------------------------------------------- nodes
    def _node(self, name):
        try:
            n = self.cam.GetNodeMap().GetNode(name)
            if n is not None and genicam.IsAvailable(n):
                return n
        except Exception:
            pass
        return None

    def get(self, name, default=None):
        n = self._node(name)
        if n is None:
            return default
        try:
            return n.GetValue()
        except Exception:
            try:
                return n.ToString()
            except Exception:
                return default

    def set(self, name, value, warn: Optional[List[str]] = None) -> bool:
        n = self._node(name)
        if n is None or not genicam.IsWritable(n):
            if warn is not None:
                warn.append(f"{name} not available/writable")
            return False
        try:
            if isinstance(value, str):
                n.FromString(value)
            else:
                n.SetValue(value)
            return True
        except Exception as e:
            if warn is not None:
                warn.append(f"{name}={value}: {e}")
            return False

    def symbolics(self, name) -> List[str]:
        n = self._node(name)
        try:
            return list(n.Symbolics) if n is not None else []
        except Exception:
            return []

    # ----------------------------------------------------------- configure
    def apply(self, s: CameraSettings, triggered: bool = True) -> List[str]:
        """Write settings to the camera. Returns a list of warnings."""
        w: List[str] = []
        self.stop()          # most features are locked while grabbing; caller restarts if needed
        self.set("PixelFormat", s.pixel_format, w)
        self.set("ExposureAuto", "Off")
        self.set("GainAuto", "Off")
        if not self.set("ExposureTime", float(s.exposure_us)):
            self.set("ExposureTimeAbs", float(s.exposure_us), w)
        if not self.set("Gain", float(s.gain_db)):
            w.append("Gain (dB) not settable")
        self.set("ReverseX", bool(s.reverse_x))
        self.set("ReverseY", bool(s.reverse_y))
        self.set("AcquisitionMode", "Continuous")
        self.set("AcquisitionFrameRateEnable", False)
        # trigger
        self.set("TriggerSelector", "FrameStart", w)
        self.set("TriggerMode", "On" if triggered else "Off", w)
        if triggered:
            self.set("TriggerSource", s.trigger_source, w)
            if s.trigger_source.startswith("Line"):
                self.set("TriggerActivation", s.trigger_activation, w)
                self.set("LineSelector", s.trigger_source)
                self.set("LineMode", "Input")
                if s.debounce_us > 0:
                    self.set("LineDebouncerTime", float(s.debounce_us))
            self.set("TriggerDelay", float(s.trigger_delay_us))
        # status output to the MCU
        if s.output_line and s.output_source and s.output_source != "Off":
            if self.set("LineSelector", s.output_line, w):
                self.set("LineMode", "Output", w)
                self.set("LineSource", s.output_source, w)
        for m in w:
            log.warning("Camera: %s", m)
        return w

    def apply_geometry(self, binning: int, roi_w: int, roi_h: int) -> List[str]:
        """Binning + centred ROI so the delivered image matches the optics model."""
        w: List[str] = []
        self.stop()
        if binning > 1 or self._node("BinningHorizontal") is not None:
            self.set("BinningHorizontal", int(binning), w if binning > 1 else None)
            self.set("BinningVertical", int(binning), w if binning > 1 else None)
        self.set("OffsetX", 0)
        self.set("OffsetY", 0)
        for size_name, off_name, want in (("Width", "OffsetX", roi_w), ("Height", "OffsetY", roi_h)):
            node = self._node(size_name)
            if node is None:
                continue
            mx = int(node.GetMax())
            inc = max(1, int(node.GetInc()))
            val = mx if want <= 0 else max(int(node.GetMin()), min(mx, want - want % inc))
            self.set(size_name, val, w)
            off = self._node(off_name)
            if off is not None and val < mx:
                oinc = max(1, int(off.GetInc()))
                o = (mx - val) // 2
                self.set(off_name, o - o % oinc, w)
        return w

    # ------------------------------------------------------------- sequencer
    def has_sequencer(self) -> bool:
        return self._node("SequencerMode") is not None

    def _execute(self, name: str, warn: List[str]) -> bool:
        n = self._node(name)
        if n is None:
            warn.append(f"{name} not available")
            return False
        try:
            n.Execute()
            return True
        except Exception as e:
            warn.append(f"{name}: {e}")
            return False

    def configure_sequencer(self, sets: List[Tuple[float, float]]) -> List[str]:
        """Program the camera sequencer: one set (exposure_us, gain_db) per frame of a repeating
        period; the camera advances to the next set after every exposure.  Lets every channel of
        a per-position multi-channel scan get its own exposure without the PC."""
        w: List[str] = []
        if not self.has_sequencer():
            return ["camera has no sequencer"]
        self.stop()
        self.set("SequencerMode", "Off", w)
        self.set("SequencerConfigurationMode", "On", w)
        sources = self.symbolics("SequencerTriggerSource")
        source = next((s for s in ("ExposureActive", "FrameStart", "ExposureStart") if s in sources), None)
        n = len(sets)
        for i, (exp, gain) in enumerate(sets):
            self.set("SequencerSetSelector", i, w)
            if not self.set("ExposureTime", float(exp)):
                self.set("ExposureTimeAbs", float(exp), w)
            self.set("Gain", float(gain), w)
            self.set("SequencerPathSelector", 0, w)
            self.set("SequencerSetNext", (i + 1) % n, w)
            if source:
                self.set("SequencerTriggerSource", source, w)
                if source == "ExposureActive":
                    self.set("SequencerTriggerActivation", "FallingEdge")
            self._execute("SequencerSetSave", w)
        self.set("SequencerSetStart", 0, w)
        self.set("SequencerConfigurationMode", "Off", w)
        self.set("SequencerMode", "On", w)
        log.info("Camera sequencer: %d sets, advance on %s", n, source or "default")
        for m in w:
            log.warning("Sequencer: %s", m)
        return w

    def disable_sequencer(self):
        if self.has_sequencer():
            self.set("SequencerMode", "Off")

    def set_exposure_gain(self, exposure_us: float, gain_db: float):
        """Change exposure/gain (allowed while grabbing on ace 2)."""
        if not self.set("ExposureTime", float(exposure_us)):
            self.set("ExposureTimeAbs", float(exposure_us))
        self.set("Gain", float(gain_db))

    def software_trigger(self):
        if self.cam is not None and self.cam.IsGrabbing():
            if self.cam.WaitForFrameTriggerReady(1000, pylon.TimeoutHandling_Return):
                self.cam.ExecuteSoftwareTrigger()
            else:
                log.warning("Camera not ready for a software trigger")

    # ---------------------------------------------------------------- grab
    def grab_one(self, timeout_ms: int = 5000) -> np.ndarray:
        """Single free-running frame (temporarily disables the trigger)."""
        self.stop()
        mode = self.get("TriggerMode")
        self.set("TriggerMode", "Off")
        try:
            res = self.cam.GrabOne(timeout_ms)
            try:
                if not res.GrabSucceeded():
                    raise RuntimeError(f"Grab failed: {res.GetErrorDescription()}")
                return res.GetArray().copy()
            finally:
                res.Release()
        finally:
            if mode:
                self.set("TriggerMode", mode)

    def start(self, callback: FrameCallback, triggered: bool, max_buffers: int = 16):
        """Start grabbing in a background thread; callback runs in that thread."""
        self.stop()
        self.set("TriggerSelector", "FrameStart")
        self.set("TriggerMode", "On" if triggered else "Off")
        self.cam.MaxNumBuffer.Value = max_buffers
        self.frames = 0
        self.errors = 0
        self._stop.clear()
        self.cam.StartGrabbing(pylon.GrabStrategy_OneByOne)

        def run():
            while not self._stop.is_set() and self.cam.IsGrabbing():
                try:
                    res = self.cam.RetrieveResult(250, pylon.TimeoutHandling_Return)
                except Exception as e:
                    log.error("RetrieveResult: %s", e)
                    break
                if res is None or not res.IsValid():
                    continue
                try:
                    if res.GrabSucceeded():
                        img = res.GetArray().copy()
                        fn, ts = self.frames, res.GetTimeStamp()
                        self.frames += 1
                        callback(img, fn, ts)
                    else:
                        self.errors += 1
                        log.error("Frame error: %s", res.GetErrorDescription())
                finally:
                    res.Release()
            try:
                self.cam.StopGrabbing()
            except Exception:
                pass

        self._thread = threading.Thread(target=run, name="pylon-grab", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        if self.cam is not None:
            try:
                if self.cam.IsGrabbing():
                    self.cam.StopGrabbing()
            except Exception:
                pass

    @property
    def grabbing(self) -> bool:
        return self._thread is not None and self._thread.is_alive()
