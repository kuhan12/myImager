"""Entry point. Without sub-command: GUI. With sub-command: headless CLI.

    wellscan                         start the GUI
    wellscan project.wsp             start the GUI with a project
    wellscan program project.wsp     store the sequence on the Zaber controller (e.g. after power-up)
    wellscan arm project.wsp         start the stored sequence (controller then waits for the MCU)
    wellscan points project.wsp      print / export the coordinate table (CSV)
    wellscan stitch RUN_DIR          stitch an acquisition run folder
    wellscan devices                 list Basler cameras and serial ports
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys

COMMANDS = ("program", "arm", "points", "stitch", "devices")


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
    from PySide6.QtWidgets import QApplication
    from .gui.main_window import MainWindow
    app = QApplication(sys.argv[:1])
    app.setApplicationName("WellScan")
    app.setOrganizationName("WellScan")
    app.setStyle("Fusion")
    w = MainWindow(argv[0] if argv else None)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
