"""USB-serial link to the WellScan MCU (reference firmware mcu/wellscan_mcu).

The PC starts a run by sending 'S' (same as pressing START). The firmware reports its state as
text lines ("RUN start", "PASS n done", "RUN done ...", "RUN aborted ..."), which are logged and
used to know when the MCU is idle again. After the last pass the firmware waits up to
REARM_TIMEOUT_MS (60 s) for another pass before it reports "RUN done" and accepts 'S' again;
end_run() sends 'X' to end that wait at once when the time point is complete.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Optional

log = logging.getLogger(__name__)


class McuLink:
    def __init__(self):
        self.ser = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.idle = threading.Event()
        self.started = threading.Event()
        self.last_line = ""

    @property
    def connected(self) -> bool:
        return self.ser is not None

    def connect(self, port: str, baud: int = 115200, boot_wait_s: float = 2.5):
        import serial
        self.close()
        if not port:
            raise ValueError("No MCU serial port selected")
        self.ser = serial.Serial(port, baud, timeout=0.2)
        self._stop.clear()
        self.idle.set()
        self._thread = threading.Thread(target=self._read_loop, name="mcu-serial", daemon=True)
        self._thread.start()
        time.sleep(boot_wait_s)          # opening the port resets most Arduino boards
        log.info("MCU connected on %s", port)

    def _read_loop(self):
        buf = b""
        while not self._stop.is_set():
            try:
                chunk = self.ser.read(256)
            except Exception as e:
                log.error("MCU serial read failed: %s", e)
                break
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode(errors="replace").strip()
                if line:
                    self._handle(line)

    def _handle(self, line: str):
        self.last_line = line
        (log.warning if line.startswith("ERR") else log.info)("MCU: %s", line)
        if line.startswith("RUN start"):
            self.idle.clear()
            self.started.set()
        elif line.startswith(("RUN done", "RUN aborted", "WellScan MCU ready")):
            self.idle.set()

    def wait_idle(self, timeout_s: float = 120.0, cancel: Optional[threading.Event] = None) -> bool:
        t0 = time.time()
        while not self.idle.wait(0.2):
            if cancel is not None and cancel.is_set():
                return False
            if time.time() - t0 > timeout_s:
                return False
        return True

    def start_run(self, confirm_s: float = 3.0) -> bool:
        """Send 'S'. Returns True when the MCU confirmed with 'RUN start'."""
        if self.ser is None:
            raise RuntimeError("MCU not connected")
        self.started.clear()
        self.ser.write(b"S")
        self.ser.flush()
        ok = self.started.wait(confirm_s)
        if not ok:
            log.warning("MCU did not confirm the start ('RUN start') within %.0f s", confirm_s)
        return ok

    def end_run(self, timeout_s: float = 10.0) -> bool:
        """Send 'X': ends the firmware's wait for another pass (or aborts a scan). True when idle."""
        if self.ser is None:
            return True
        if not self.idle.is_set():
            self.ser.write(b"X")
            self.ser.flush()
        return self.idle.wait(timeout_s)

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(1.0)
            self._thread = None
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
