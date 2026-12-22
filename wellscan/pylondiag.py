"""Diagnose why the Basler pylon library cannot load (e.g. Windows exception 0xC06D007E).

    python run_wellscan.py pylondiag

Checks each DLL pylon needs one by one with ctypes (a failed load raises an error here instead of
crashing), lists environment settings that make pylon load foreign DLLs, then creates the pylon
USB transport layer in a separate process and reports how that ended.

`probe-pylon` (used by the GUI) only creates the transport layers and lists cameras; the GUI runs it
in a separate process first, so a crash inside a driver DLL cannot take the GUI down.
"""
from __future__ import annotations

import os
import subprocess
import sys

_COMPILED = "__compiled__" in globals()


def is_store_python() -> bool:
    """True for the Microsoft Store Python (also inside a venv made from it)."""
    paths = (sys.executable, sys.base_prefix, getattr(sys, "_base_executable", ""))
    return any("WindowsApps" in (p or "") for p in paths)


_SYSTEM_PYLON_VARS = ("GENICAM_GENTL32_PATH", "GENICAM_GENTL64_PATH", "GENICAM_CLPROTOCOL",
                      "PYLON_DEV_DIR", "PYLON_ROOT", "PYLON_HOME")


def isolate_env(env=None) -> dict:
    """Copy of the environment without a system-wide Basler pylon installation, so pypylon uses
    only its own bundled DLLs. Mixing them (an installed pylon on PATH / GENICAM_* plus pypylon of
    another version) makes pylon load DLLs that do not match. WELLSCAN_KEEP_SYSTEM_PYLON=1 keeps it."""
    env = dict(os.environ if env is None else env)
    if env.get("WELLSCAN_KEEP_SYSTEM_PYLON"):
        return env
    for k in _SYSTEM_PYLON_VARS:
        env.pop(k, None)
    for k in list(env):
        if k.upper() == "PATH":
            env[k] = os.pathsep.join(p for p in env[k].split(os.pathsep)
                                     if not ("basler" in p.lower() and "pylon" in p.lower()))
    return env


def isolate_process():
    """Apply isolate_env() to this process (call before importing pypylon)."""
    new = isolate_env()
    for k in list(os.environ):
        if k not in new:
            del os.environ[k]
    os.environ.update(new)


def self_command(*args: str) -> list:
    """Command line that runs this program (source or compiled) with the given sub-command."""
    if _COMPILED:
        return [sys.argv[0], *args]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import sys; sys.path.insert(0, %r); from wellscan.app import main; main(%r)"
            % (root, list(args)))
    return [sys.executable, "-c", code]


def exit_code_text(rc: int) -> str:
    h = f"0x{rc & 0xFFFFFFFF:08X}"
    names = {"0xC06D007E": "a DLL was not found (delay-load)",
             "0xC06D007F": "a function was not found in a DLL (wrong DLL version)",
             "0xC0000005": "access violation",
             "0xC0000135": "a DLL was not found",
             "0xC0000139": "entry point not found (wrong DLL version)"}
    return f"{rc} = {h}" + (f": {names[h]}" if h in names else "")


def probe(tls: list) -> int:
    """Child process: create the transport layers and print the cameras (one per line)."""
    if not os.environ.get("WELLSCAN_RAW_ENV"):
        isolate_process()
    from pypylon import pylon
    f = pylon.TlFactory.GetInstance()
    for name in tls:
        print(f"TL {name}", flush=True)
        if name.lower() == "all":
            devs = f.EnumerateDevices()
        else:
            tl = f.CreateTl(name)
            if tl is None:
                print(f"MISSING {name}", flush=True)
                continue
            devs = tl.EnumerateDevices()
        for d in devs:
            print(f"CAM {d.GetSerialNumber()}\t{d.GetModelName()}", flush=True)
    return 0


def run_probe(tls: list, timeout: float = 60, raw_env: bool = False) -> tuple:
    """(ok, message). Runs `probe-pylon` in a separate process."""
    env = dict(os.environ)
    if raw_env:
        env["WELLSCAN_RAW_ENV"] = "1"
    try:
        r = subprocess.run(self_command("probe-pylon", ",".join(tls)), capture_output=True, env=env,
                           text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return False, "The camera search did not finish within %d s." % timeout
    if r.returncode == 0:
        return True, r.stdout
    out = (r.stdout + r.stderr).strip().splitlines()
    last_tl = next((l[3:] for l in reversed(out) if l.startswith("TL ")), "?")
    msg = (f"The Basler pylon library crashed while loading transport layer '{last_tl}' "
           f"(exit code {exit_code_text(r.returncode)}).\n\n"
           "Run  python run_wellscan.py pylondiag  in a terminal to find the missing DLL.")
    tail = [l for l in out if not l.startswith(("TL ", "CAM "))][-6:]
    if tail:
        msg += "\n\n" + "\n".join(tail)
    return False, msg


def run() -> int:
    print(f"Python     {sys.version}")
    print(f"Executable {sys.executable}")
    if is_store_python():
        print(f"  !! This is the Microsoft Store Python ({sys.base_prefix}).\n"
              "     It ignores PATH when loading DLLs, which breaks driver libraries such as pylon.\n"
              "     Install Python from python.org and recreate the .venv (see README).")
    try:
        import pypylon
    except Exception as e:
        print(f"pypylon    cannot be imported: {e}")
        return 1
    pdir = os.path.dirname(pypylon.__file__)
    try:
        from importlib.metadata import version
        pver = version("pypylon")
    except Exception:
        pver = getattr(pypylon, "__version__", "?")
    print(f"pypylon    {pver} in {pdir}")

    print("\nEnvironment")
    for k in sorted(os.environ):
        if k.upper().startswith(("PYLON", "GENICAM", "GENTL", "WELLSCAN")):
            print(f"  {k}={os.environ[k]}")
    hits = [p for p in os.environ.get("PATH", "").split(os.pathsep)
            if any(w in p.lower() for w in ("pylon", "genicam", "basler", "gentl"))]
    for p in hits:
        print(f"  PATH contains {p}")
    if not hits:
        print("  (no pylon/GenICam folders on PATH)")

    failed = 0
    if os.name == "nt":
        import ctypes
        sysdir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        print("\nWindows DLLs")
        for dll in ("winusb.dll", "setupapi.dll", "iphlpapi.dll", "bcrypt.dll", "shlwapi.dll",
                    "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
            where = os.path.join(sysdir, dll)
            try:
                h = ctypes.WinDLL(dll)
                from ctypes import wintypes
                buf = ctypes.create_unicode_buffer(1024)
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.GetModuleFileNameW.argtypes = (wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD)
                k32.GetModuleFileNameW(h._handle, buf, 1024)
                print(f"  OK      {dll:22s} {buf.value}")
            except OSError as e:
                failed += 1
                print(f"  FAILED  {dll:22s} {e}  (in System32: {os.path.exists(where)})")
        for p in os.environ.get("PATH", "").split(os.pathsep):
            f = os.path.join(p, "winusb.dll")
            if p and os.path.isfile(f) and os.path.normcase(os.path.dirname(f)) != os.path.normcase(sysdir):
                print(f"  !! another winusb.dll on PATH: {f}")

        print("\npylon DLLs (in load order)")
        try:
            os.add_dll_directory(pdir)
        except Exception:
            pass
        order = ["vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"]
        order += sorted(f for f in os.listdir(pdir) if f.lower().endswith("_basler_pylon_v1.dll")
                        and f.lower().startswith(("log4cpp", "log_", "gcbase", "mathparser", "xmlparser")))
        order += sorted(f for f in os.listdir(pdir) if f.lower().startswith(("genapi", "nodemapdata")))
        order += sorted(f for f in os.listdir(pdir) if f.lower().startswith("pylonbase"))
        order += sorted(f for f in os.listdir(pdir) if f.lower().startswith("uxapi"))
        order += sorted(f for f in os.listdir(pdir) if f.lower().startswith("pylonusb"))
        for dll in order:
            full = os.path.join(pdir, dll)
            if not os.path.isfile(full):
                continue
            try:
                ctypes.WinDLL(full)
                print(f"  OK      {dll}")
            except OSError as e:
                failed += 1
                print(f"  FAILED  {dll}: {e}")

    print("\nCreate the USB transport layer, system pylon visible (separate process)")
    ok_raw, out_raw = run_probe(["BaslerUsb"], raw_env=True)
    if not ok_raw:
        print("  " + out_raw.splitlines()[0])
    elif "MISSING" in out_raw:
        print("  USB transport layer not available")
    else:
        print("  OK")
    print("\nCreate the USB transport layer, as WellScan does it: pypylon only (separate process)")
    ok, out = run_probe(["BaslerUsb"])
    if ok:
        cams = [l[4:] for l in out.splitlines() if l.startswith("CAM ")]
        if any(l.startswith("MISSING") for l in out.splitlines()):
            print("  USB transport layer not available")
            failed += 1
        else:
            print("  OK - cameras: " + (", ".join(cams) if cams else "none connected"))
    else:
        failed += 1
        print("  " + out.replace("\n", "\n  "))
    print("\nRESULT: " + ("pylon works" if not failed else "problems found - send this whole output"))
    return 1 if failed else 0
