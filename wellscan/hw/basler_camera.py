"""Basler camera (ace 2 Pro a2A4504-18umPRO, USB3) via pypylon.

Hardware triggering: the MCU drives the camera trigger input (default Line1,
opto-isolated on ace 2) with a rising edge once the stage reports "in
position".  Optionally the camera's ExposureActive signal is routed to an
output line (default Line2) so the MCU knows when it may move the stage again.
"""
from __future__ import annotations

import logging
import os
import threading
import time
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
        from ..pylondiag import isolate_process
        isolate_process()       # keep a system-wide pylon installation out of this process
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
    # Only the transport layers that are needed are loaded. Asking pylon for "all devices" loads
    # every transport layer (GigE, CoaXPress, third-party GenTL producers...), and one with a
    # missing DLL crashes the whole program (Windows exception 0xC06D007E). The a2A4504 is a
    # USB3 camera, so by default only the USB layer (plus the emulator if PYLON_CAMEMU is set)
    # is used. WELLSCAN_PYLON_TL overrides this: e.g. "BaslerUsb,BaslerGigE", or "all".
    _tls: dict = {}

    @staticmethod
    def transport_layers() -> List[str]:
        env = os.environ.get("WELLSCAN_PYLON_TL", "").strip()
        if env:
            return [t.strip() for t in env.split(",") if t.strip()]
        tls = ["BaslerUsb"]
        if os.environ.get("PYLON_CAMEMU"):
            tls.append("BaslerCamEmu")
        return tls

    _probed = False

    @classmethod
    def _safety_probe(cls):
        """Before pylon loads its transport layers in this process, do it once in a separate
        process: a missing DLL there crashes the child, not the GUI, and becomes an error."""
        if cls._probed or os.environ.get("WELLSCAN_NO_PROBE"):
            return
        from ..pylondiag import run_probe
        ok, msg = run_probe(cls.transport_layers())
        if not ok:
            raise RuntimeError(msg)
        cls._probed = True

    @classmethod
    def _enumerate(cls):
        """List of (transport layer, DeviceInfo) for the configured transport layers."""
        cls._safety_probe()
        _require_pylon()
        factory = pylon.TlFactory.GetInstance()
        names = cls.transport_layers()
        if any(n.lower() == "all" for n in names):
            return [(factory, d) for d in factory.EnumerateDevices()]
        out = []
        for name in names:
            tl = cls._tls.get(name)
            if tl is None:
                try:
                    tl = factory.CreateTl(name)
                except Exception as e:
                    log.warning("pylon transport layer %s is not available: %s", name, e)
                    continue
                if tl is None:
                    log.warning("pylon transport layer %s is not available", name)
                    continue
                cls._tls[name] = tl
            out.extend((tl, d) for d in tl.EnumerateDevices())
        return out

    @classmethod
    def list_devices(cls) -> List[Tuple[str, str]]:
        return [(f"{d.GetModelName()}  SN {d.GetSerialNumber()}", d.GetSerialNumber())
                for _, d in cls._enumerate()]

    @property
    def is_open(self) -> bool:
        return self.cam is not None and self.cam.IsOpen()

    def open(self, serial: str = "") -> str:
        self.close()
        found = self._enumerate()
        if serial:
            found = [(tl, d) for tl, d in found if d.GetSerialNumber() == serial]
        if not found:
            raise RuntimeError(f"Camera {serial} not found" if serial else
                               "No camera found (searched: " + ", ".join(self.transport_layers()) +
                               "). Check the USB3 cable and that the Basler pylon USB driver is installed.")
        tl, di = found[0]
        self.cam = pylon.InstantCamera(tl.CreateDevice(di))
        self.cam.Open()
        info = self.cam.GetDeviceInfo()
        s = f"{info.GetModelName()} SN {info.GetSerialNumber()} ({self.get('Width')}x{self.get('Height')})"
        log.info("Camera opened: %s", s)
        return s

    def close(self):
        self.stop()
        if self.grabbing:       # never destroy the device under a running grab thread
            log.error("Camera not closed: grab thread still running")
            return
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

    def start(self, callback: FrameCallback, triggered: bool, max_buffers: int = 16,
              live: bool = False, live_fps: float = 10.0):
        """Start grabbing in a background thread; callback runs in that thread.

        live=True (preview): keep only the newest frame (LatestImageOnly, 3 buffers) and copy at
        most live_fps frames per second. A 4512x4512 frame is 20 MB: copying every frame plus 16
        queued buffers costs ~0.5 GB/s of memory traffic for a preview nobody can see that fast.
        """
        self.stop()
        if self.grabbing:
            raise RuntimeError("The previous grab did not stop; close and reopen the camera")
        self.set("TriggerSelector", "FrameStart")
        self.set("TriggerMode", "On" if triggered else "Off")
        self.cam.MaxNumBuffer.Value = 3 if live else max_buffers
        self.frames = 0
        self.errors = 0
        self._stop.clear()
        self.cam.StartGrabbing(pylon.GrabStrategy_LatestImageOnly if live else pylon.GrabStrategy_OneByOne)
        cam, stop_ev = self.cam, self._stop
        min_dt = 1.0 / live_fps if live and live_fps > 0 else 0.0

        def run():
            last = 0.0
            try:
                while not stop_ev.is_set() and cam.IsGrabbing():
                    try:
                        res = cam.RetrieveResult(250, pylon.TimeoutHandling_Return)
                    except Exception as e:
                        log.error("RetrieveResult: %s", e)
                        break
                    if res is None or not res.IsValid():
                        continue
                    try:
                        if res.GrabSucceeded():
                            fn = self.frames
                            self.frames += 1
                            now = time.monotonic()
                            if min_dt and now - last < min_dt:
                                continue            # preview: drop frames we would not show
                            last = now
                            img = res.GetArray().copy()
                            callback(img, fn, res.GetTimeStamp())
                        else:
                            self.errors += 1
                            log.error("Frame error: %s", res.GetErrorDescription())
                    finally:
                        res.Release()
            except Exception as e:      # never let a Python error kill the loop silently
                log.error("Grab loop stopped: %s", e)
            finally:
                try:
                    cam.StopGrabbing()      # stopped by the thread that grabs, not by another one
                except Exception:
                    pass

        self._thread = threading.Thread(target=run, name="pylon-grab", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0):
        """Stop grabbing. The grab thread stops the camera itself; we only wait for it, so pylon
        is never stopped or closed while that thread is still inside RetrieveResult."""
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout)
            if t.is_alive():
                log.error("Camera grab thread did not stop within %.0f s", timeout)
                return              # keep self._thread: grabbing stays True, close() will refuse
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
