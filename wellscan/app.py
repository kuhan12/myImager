"""Entry point. Without sub-command: GUI. With sub-command: headless CLI.

    wellscan                         start the GUI
    wellscan project.wsp             start the GUI with a project
    wellscan program project.wsp     store the sequence on the Zaber controller (e.g. after power-up)
    wellscan arm project.wsp         start the stored sequence (controller then waits for the MCU)
    wellscan points project.wsp      print / export the coordinate table (CSV)
    wellscan stitch RUN_DIR          stitch an acquisition run folder
    wellscan orient RUN_DIR          detect image rotation/mirror and µm/px
    wellscan videos EXP_DIR          time-lapse videos of an experiment folder
    wellscan devices                 list Basler cameras and serial ports
    wellscan selftest                check every component and open a test window (troubleshooting)
    wellscan pylondiag               find out why the Basler pylon library does not load

Start-up problems are written to the log file shown by `wellscan selftest`
(Windows: %LOCALAPPDATA%\\WellScan\\wellscan.log, Linux: ~/.local/state/wellscan/wellscan.log).
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys

COMMANDS = ("program", "arm", "points", "stitch", "videos", "orient", "devices")


def log_path():
    from pathlib import Path
    import os
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "WellScan"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "wellscan"
    base.mkdir(parents=True, exist_ok=True)
    return base / "wellscan.log"


def _setup_logging():
    """Console + log file; native crashes (faulthandler) go to the console, or to the log
    file when there is no console (compiled GUI build started by double-click)."""
    import faulthandler
    path = log_path()
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    if sys.stderr is not None:
        faulthandler.enable(sys.stderr)
    else:
        faulthandler.enable(open(path, "a", encoding="utf-8"))  # keep the file open for the process lifetime
    return path


def _show_startup_error(text: str):
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication.instance() or QApplication(sys.argv[:1])
        QMessageBox.critical(None, "WellScan could not start", text)
    except Exception:
        pass


def _cli(argv):
    from .core.project import Project
    from .core.scan import build_frames, out_of_range, plan_scan

    ap = argparse.ArgumentParser(prog="wellscan", description="WellScan command line")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("program", "arm", "points"):
        s = sub.add_parser(name)
        s.add_argument("project")
        s.add_argument("--port", help="override the serial port stored in the project")
        if name == "points":
            s.add_argument("-o", "--output", help="CSV file (default: stdout)")
    s = sub.add_parser("stitch")
    s.add_argument("run_dir")
    s.add_argument("-o", "--output")
    s.add_argument("--wells", help="comma separated, default all")
    s.add_argument("--no-refine", action="store_true")
    s.add_argument("--scale", type=float)
    s = sub.add_parser("orient", help="detect image rotation/mirror and µm/px from a run")
    s.add_argument("run_dir")
    s.add_argument("--well")
    s = sub.add_parser("videos", help="time-lapse videos of an experiment folder")
    s.add_argument("experiment_dir")
    sub.add_parser("devices")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if a.cmd == "devices":
        from .hw.basler_camera import BaslerCamera
        from .hw.zaber_stage import list_serial_ports
        cams = BaslerCamera.list_devices()
        print("Basler cameras:", *(f"  {c[0]}" for c in cams) or ["  (none)"], sep="\n")
        print("Serial ports:", *(f"  {p}" for p in list_serial_ports()) or ["  (none)"], sep="\n")
        return 0

    if a.cmd == "orient":
        from .core.orient_detect import detect_orientation, is_clear_winner
        res = detect_orientation(a.run_dir, a.well)
        b = res[0]
        print(f"Best: Image rotation {b.rot90 * 90}° CCW, mirror {'on' if b.mirror else 'off'}"
              + (f", measured {b.um_per_px:.3f} µm/px" if b.um_per_px else "")
              + ("" if is_clear_winner(res) else "  (NOT a clear winner - check the result)"))
        return 0

    if a.cmd == "videos":
        from .core.timelapse import make_videos
        files = make_videos(a.experiment_dir, progress=lambda k, n, s: print(f"\r{k}/{n} {s}   ", end=""))
        print(f"\n{len(files)} videos written")
        return 0

    if a.cmd == "stitch":
        from .core.runfile import read_manifest
        from .core.stitch import stitch_run
        project, _, _ = read_manifest(a.run_dir)
        st = project.stitch
        if a.no_refine:
            st.refine = False
        if a.scale:
            st.output_scale = a.scale
        wells = [w.strip() for w in a.wells.split(",")] if a.wells else None
        out = stitch_run(a.run_dir, a.output, st, wells, log=print)
        chans = {p.parent.name for p in out}
        print(f"{len({p.stem for p in out})} wells stitched" + (f" x {len(chans)} channels" if len(chans) > 1 else ""))
        return 0

    project = Project.load(a.project)
    if a.port:
        project.zaber.port = a.port
    pts = plan_scan(project.plate, project.optics, project.scan, project.calib)
    if a.cmd == "points":
        fh = open(a.output, "w", newline="") if a.output else sys.stdout
        w = csv.writer(fh)
        w.writerow(["index", "well", "tile_row", "tile_col", "plate_x_mm", "plate_y_mm", "stage_x_mm", "stage_y_mm"])
        for p in pts:
            w.writerow([p.index, p.well, p.tile_row, p.tile_col, f"{p.plate_x:.4f}", f"{p.plate_y:.4f}",
                        f"{p.stage_x:.4f}", f"{p.stage_y:.4f}"])
        return 0
    bad = out_of_range(pts, project.calib)
    if bad:
        print(f"ERROR: {len(bad)} positions outside the stage travel limits", file=sys.stderr)
        return 2
    from .hw.zaber_stage import ZaberStage
    stage = ZaberStage()
    print(stage.connect(project.zaber))
    try:
        if a.cmd == "program":
            frames = build_frames(pts, project.wheel)
            n = stage.program_sequence(pts, progress=lambda k, n: print(f"\r{k}/{n}", end="", flush=True),
                                       frames=frames, wheel=project.wheel)
            print(f"\nStored {len(pts)} positions ({n} commands)")
            if project.wheel.mode == "per_pass":
                print("Note: one pass per channel - start the run from the GUI (the PC changes filters).")
        else:
            stage.arm(project.wheel)
            print("Armed - controller waits for the MCU")
    finally:
        stage.disconnect()
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in COMMANDS:
        try:
            code = _cli(argv)
        except KeyboardInterrupt:
            code = 130
        except Exception as e:     # concise message instead of a traceback for end users
            print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
            code = 1
        sys.exit(code)
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        return
    if argv and argv[0] == "probe-pylon":       # internal: used by the GUI's camera search
        from .pylondiag import probe
        sys.exit(probe((argv[1] if len(argv) > 1 else "BaslerUsb").split(",")))
    if argv and argv[0] == "pylondiag":
        from .pylondiag import run as diag
        sys.exit(diag())
    if argv and argv[0] == "selftest":
        from .selftest import run
        print(f"  Log file  {log_path()}", flush=True)
        sys.exit(run())
    path = _setup_logging()
    from . import __version__
    if sys.stdout is not None:
        print(f"WellScan {__version__} starting (Python {sys.version.split()[0]}) - log: {path}", flush=True)
    try:
        from PySide6.QtWidgets import QApplication
        from .gui.main_window import MainWindow
        app = QApplication(sys.argv[:1])
        app.setApplicationName("WellScan")
        app.setOrganizationName("WellScan")
        app.setStyle("Fusion")
        w = MainWindow(argv[0] if argv else None)
        w.show()
        w.raise_()
        w.activateWindow()
        if sys.stdout is not None:
            print("Window open - close it to exit.", flush=True)
    except Exception:
        import traceback
        tb = traceback.format_exc()
        logging.getLogger("wellscan").error("Start-up failed:\n%s", tb)
        if sys.stderr is not None:
            print(tb, file=sys.stderr, flush=True)
        _show_startup_error(f"{tb.strip().splitlines()[-1]}\n\nDetails: {path}")
        sys.exit(1)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
