# WellScan

Desktop application (Windows + Linux) for imaging 96- and 384-well plates with

* a **Zaber X-ASR100B120B-SE03D12** XY stage (positions stored on the controller, paced by an MCU over digital IO),
* a **Basler a2A4504-18umPRO** (ace 2 Pro, 4504 × 4504 px, 2.74 µm pixels), hardware-triggered by the same MCU,
* a Zaber filter wheel for **multi-channel imaging** (e.g. brightfield + fluorescence channels).

It plans the scan from the plate and optics data you enter, computes the stage coordinates, writes them to the
Zaber controller, configures the camera for triggered capture, saves every frame with its position and channel,
and stitches the tiles into **one image per well and channel**.

```
┌──────────── PC (WellScan) ────────────┐     only for setup / acquisition storage
│ plate + optics ─► scan plan ─► coords  │
│ coords ──USB/serial──► Zaber stream buffer (stored on controller)
│ camera settings ──USB3──► Basler       │
│ frames ◄──USB3── Basler ─► run folder ─► stitcher ─► A1.tif, A2.tif …
└────────────────────────────────────────┘
        MCU  ──STEP──►  Zaber DI1          Zaber DO1 ──READY──► MCU
        MCU  ──TRIG──►  camera Line1       camera Line2 ──EXPOSING──► MCU
                                           Zaber DO2 ──DONE──► MCU
```

## Why Python + Nuitka (platform decision)

| Option | Cross-platform | Vendor SDK support | Decompilation risk | Effort |
|---|---|---|---|---|
| Python + PyInstaller | ✔ | ✔ pypylon, zaber-motion (official) | **high** (bundles .pyc → trivially decompiled) | low |
| **Python + Nuitka (chosen)** | ✔ | ✔ same official SDKs | **low**: compiled to C → native machine code, no bytecode | low |
| C# / .NET | ✔ (Avalonia) | ✔ | high (IL decompiles to readable C#; needs obfuscator) | medium |
| C++ / Qt | ✔ | ✔ | low | high |

Nuitka translates every module of the app into C and compiles it with MSVC/GCC. The shipped program contains
machine code, like a C++ application, so the readable-source decompilation risk you mentioned for Python
does not apply. The GUI is Qt (PySide6, LGPL, linked dynamically) and looks and behaves the same on Windows and
Linux. Both hardware SDKs are the vendors' official Python packages, and they bundle their native drivers.
For development you run the plain sources with VS Code (or any editor). Only the release is compiled.

## Install (development)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux: source .venv/bin/activate
pip install -r requirements.txt
python run_wellscan.py                 # GUI
python -m pytest                       # tests (no hardware needed; camera test uses the pylon emulator)
```

* **Basler:** `pypylon` contains the pylon runtime. On Linux, install the pylon udev rules
  (from the Basler pylon package) so a normal user can open the USB3 camera, and raise the usbfs memory
  (`usbcore.usbfs_memory_mb=1000`) for the 20 MB frames.
* **Zaber:** on the first connection the Zaber library downloads its device database from zaber.io and then
  caches it, so later use works offline. Linux users need to be in the `dialout` group for `/dev/ttyUSB*`.
* Camera emulation for testing without hardware: set `PYLON_CAMEMU=1` before starting.

## Troubleshooting: "Windows fatal exception code 0xc06d007e" when searching for cameras

This means a pylon transport-layer DLL could not be loaded. The two known causes are the
**Microsoft Store Python** (also a `.venv` created from it: it ignores `PATH` when loading DLLs) and a
system-wide **pylon Software Suite** of another version mixing its DLLs with pypylon's. WellScan
hides the system pylon from its own process (set `WELLSCAN_KEEP_SYSTEM_PYLON=1` to disable); for the
Store Python, install Python from python.org, delete `.venv` and create it again with
`py -3.13 -m venv .venv`. WellScan only loads the **USB**
transport layer (the a2A4504 is a USB3 camera), which avoids broken GigE/CoaXPress or third-party
GenTL layers. If it still happens:

1. Install the Microsoft Visual C++ 2015-2022 Redistributable **x64**.
2. Install the Basler pylon Software Suite (choose the USB3 Vision driver) and reboot.
3. Check `echo %GENICAM_GENTL64_PATH%` and `PATH` for other camera vendors' GenTL folders.
4. `pip install --force-reinstall pypylon`
5. Run `python run_wellscan.py pylondiag`: it loads each pylon DLL one by one and names the one that fails.

To search other transport layers set `WELLSCAN_PYLON_TL`, e.g. `set WELLSCAN_PYLON_TL=BaslerUsb,BaslerGigE`
(or `all`).

## Troubleshooting: no window appears

1. Run the self-test from the activated environment:
   ```bat
   .venv\Scripts\activate
   python run_wellscan.py selftest
   ```
   It checks every component, opens a test window and then the main window, printing each step
   *before* it runs. If the program stops without a message, the **last printed step** is the part that
   crashed. Send that output when asking for help.
2. A normal start prints `WellScan x.y starting ... - log: <file>` and then `Window open`. If **nothing at all** is
   printed, `python` is not the interpreter you installed. Check `where python` (Windows): the first entry must be
   `...\.venv\Scripts\python.exe`, not `...\WindowsApps\python.exe`. On Windows 11, turn off
   *Settings → Apps → Advanced app settings → App execution aliases → python.exe / python3.exe*.
3. Start-up errors and native crash reports go to the log file
   (Windows `%LOCALAPPDATA%\WellScan\wellscan.log`, Linux `~/.local/state/wellscan/wellscan.log`).

## Build the protected release

```bash
pip install nuitka ordered-set zstandard      # + Windows: VS Build Tools C++ (or Nuitka fetches MinGW)
python build_scripts/build.py                 # → dist/run_wellscan.dist/WellScan(.exe)  (folder)
python build_scripts/build.py --onefile       # → dist/WellScan(.exe)                    (single file)
```

Build on each target OS (Nuitka does not cross-compile): Windows builds on Windows, Linux builds on the
oldest Linux distribution you need to support.


## Camera position and image orientation

*Plate & optics → Camera position* tells WellScan where the camera looks from:

- **Above the plate (looking down)**: the image is used as it is.
- **Below the plate (inverted, looking up through the bottom)**: the camera sees the plate
  mirrored left-right, and WellScan mirrors it back.

Stitched wells and the overview are always shown as seen from above, with A1 at the top left.
*Image rotation* and *Mirror horizontally* only correct how the camera is mounted.

To check the settings, open Live view and jog the stage. Moving to a higher column should
move the image content left, and moving to a higher row should move it up. If the content
moves the wrong way, first check the stage calibration: teach A1, A12 and H1. Only then
adjust the rotation or mirror.
## Workflow (GUI tabs)

### 1 · Plate & optics
* **Plate preset:** 96 / 384 (also 24, 48, 1536) SBS footprints. Every value is editable: rows, columns,
  pitch, A1 offset, and well shape and size. **Set the well size to the imaging (bottom) size from your plate's drawing.**
* **Optics:** sensor pixels and pixel size (prefilled for the a2A4504), binning and ROI, then the scale from one of three sources:
  * *Optical magnification* (e.g. 4×),
  * *Lens*: focal length + object distance, using the thin lens: M = f / (d − f). The lens-to-sensor distance is also shown.
  * *Measured µm/pixel*: the most accurate. Image a stage micrometer and enter the value.

  The app shows the object pixel size and the **field of view in mm**.
* **Image rotation / mirror / fine rotation** map the camera image onto the plate axes. Pick the setting at which the
  live image shows column numbers increasing to the right and rows (A → H) increasing downward.
* **Scan pattern**
  * *Tile grid per well*: when the FOV is smaller than a well, a grid of tiles covers each well (well size +
    margin) with at least the requested overlap. Tiles that miss a round well are skipped.
  * *Area grid*: when one FOV covers several wells (low magnification, typical for 384), a single grid covers the
    selected wells and the stitcher cuts out each well.
  * Click or drag on the plate preview to choose wells. The preview shows tiles, the scan path, the visiting
    order number in every well, and the live camera position.
  * **Well order** (the order the stage visits the wells):
    * *Rows* (Z: A1→A12, B1→B12 …) or *Columns* (N: A1→H1, A2→H2 …), each also *serpentine* (every second
      line reversed, shortest path).
    * *Blocks of wells*: the plate is cut into blocks of *W columns × H rows*. Blocks are visited in the *block
      order*, and the wells inside each block in the *order inside block*. Example: 4 × 2 with Z/Z gives
      A1 A2 A3 A4 B1 B2 B3 B4 → A5 … B8 → A9 … B12 → C1 … ; 4 × 1 gives A1–A4 → A5–A8 → A9–A12 → B1–B4 ….
    * *Custom list*: wells in the order you write them, e.g. `A1-A4, A5-A8, B1-B4`. `A1-A4` runs along a row,
      `A1-H1` down a column, `A4-A1` backwards, `C3-D6` is a rectangle (row by row). Selected wells that are not
      listed follow at the end, row by row; listed wells that are not selected are skipped.
  * **Tile order in well**: the same four line patterns for the tiles inside each well (or the area grid).
  * **Compare scan times of all patterns…** estimates the run time of every well order × tile order with your
    plate, wells, optics, stage speed/acceleration, settle time and exposure, fastest first; *Use selected
    pattern* applies one. Serpentine orders (e.g. *Columns, serpentine*: A1→H1, H2→A2, …) are usually fastest.
    The dialog also splits time into *moving* (depends on the pattern) and *fixed* (settle + exposure + handshake
    per image): stage acceleration, settle time and overlap usually matter more than the pattern.
  * The order only changes the stage path. Stitching does not depend on it, but the stored Zaber sequence does:
    **re-program the controller (Program tab ①) after changing the order.**

### 2 · Stage & calibration
Connect (serial port, device address, axis numbers for X and Y). Then **Home**, jog, and **read the travel limits**.

**Calibration (plate → stage coordinates).** Open the camera live view (tab 4), centre a well on the crosshair, type its
name and press **Teach**.
* 1 well → offset only (uses the axis signs and swap setting),
* 2 wells (e.g. A1 + A12) → also the plate rotation and scale,
* 3 wells (A1, A12, H1) → full affine (handles any skew). The RMS residual is displayed.

Use **Centre well under camera** to check the calibration on any well.

> **Plate size vs. travel:** A1→A12 is 99 mm, so a full 96-well row with edge tiles needs about 106 mm of travel.
> Mount the plate with its **long side along the 120 mm axis** (tick *Stage X moves along plate rows* if that's
> the X axis). Points outside the limits are shown in red and cannot be programmed.

**Three USB connections (XY, filter wheel, Z).** Each Zaber controller on its own USB cable is its own
COM port (Windows Device Manager → Ports; unplug one to see which disappears):
* **XY stage**: Stage tab → *XY stage*, its COM port.
* **Filter wheel**: Filters tab → mode *One pass per channel*, untick *On the stage's serial connection*, pick
  the wheel's COM port. On its own port the device address does not matter (the only device is used).
* **Z stage**: Stage tab → *Z focus stage*, tick *Use Z stage*, pick its COM port, *Connect Z*, *Home Z*.
  Find focus in live view with Z+/Z− (µm steps), then *Set focus = current Z*. **Set the Z limits** (*Read*,
  then lower the max) so the objective can never touch the plate; the app refuses moves outside them.

The app refuses to open two connections on the same COM port. The XY sequence still runs on the XY controller from
the MCU; Z is moved by the PC: to the focus position before every scan, every pass (one pass per channel, plus
the channel's *Z offset* from the Filters table, for filters that focus differently) and every time-lapse time
point. The Filters tab's *Go* button also moves Z to that channel's focus.

**Autofocus & focus map** (Stage tab, needs the Z stage and an open camera):
* **Autofocus here**: at the current XY, Z is swept ±*Search* in *coarse* steps, then around the best one in *fine*
  steps; every image is scored with a sharpness metric (*laplacian* default; *tenengrad* for edges, *brenner* fast,
  *normvar* for low-contrast / phase samples) on the central *Scored area*, and the peak is refined with a parabola
  fit. Sweeps always run upwards (approach from below by *Backlash approach*). If nothing is sharp in the range it
  searches 2 ranges further on each side; if still nothing, Z goes back and you get a message. With *set as focus
  position* the result becomes the focus used by scans. Tips: focus roughly by hand first, use a well with cells
  or structure, avoid saturation, fine step ≈ ⅓ of the depth of field (5×: 5 µm, 10×: 2 µm, 20×: 1 µm).
* **Measure focus map**: autofocus at a few wells (default 4 corners + centre) and fit a plane. Shows how much the
  focus changes across the plate. If that is more than the depth of field, *Use the focus map*: PC-paced runs
  (simulate / software trigger) move Z for every well; MCU-paced runs use the map's Z at the centre of the scanned
  wells (the MCU sequence on the XY controller cannot move a Z stage on another controller).
* **Time-lapse drift correction** (Time-lapse tab): *Autofocus before every time point* at a reference well and shift
  the focus (and the map) by the change; logged per time point in `experiment.json` (`drift_um`).

### 3 · Filters & channels (multi-channel imaging)
Each channel has a name, a wheel position (1-based, like Zaber's `move index n`), an exposure and gain, and an optional
pixel offset that corrects a filter-wedge or chromatic shift during stitching. **Go** moves the wheel and sets that
exposure, so you can check each channel in the live view. Choose one of three modes:

| Mode | Hardware | How it runs | Exposure per channel |
|---|---|---|---|
| **No filter wheel** | – | one frame per position | Camera tab |
| **Separate wheel – one pass per channel** | wheel is its own Zaber device (on the stage's daisy chain or its own port) | the XY sequence is stored **once**. For each channel the PC turns the wheel, sets the exposure and re-arms the stage, and the MCU paces each pass as usual. Start it from the Camera tab. | set by the PC before each pass |
| **Wheel on the XY controller – all channels per position** | wheel connected as an extra axis of the XY controller (e.g. axis 3) | the stored stream itself moves the wheel between frames, so **no PC is needed** for motion and every channel is taken at exactly the same stage position | **camera sequencer**: one set per channel, advanced after each exposure |

* *Serpentine* channel order (1,2,3 then 3,2,1 at the next position) halves the wheel moves in the per-position mode.
* The MCU handshake is unchanged: each channel is just one more frame. For the per-pass mode, the reference firmware's
  `AUTO_CONTINUE` waits for the PC to re-arm (DONE goes low) and runs the next pass by itself.
* "Software trigger" in the Camera tab runs a per-pass acquisition **with the PC simulating the MCU** (moves +
  software triggers), which makes it a full test before wiring.
* Without a camera sequencer, all channels of a per-position run share the first channel's exposure (the app warns).
  The per-pass mode never needs the sequencer.

### 4 · Program Zaber
Shows the coordinate table (export it as CSV). **① Program** stores the sequence in the controller's stream buffer.
**② Arm** starts it, and the controller then waits for the MCU. The PC can be disconnected after arming.

Per position, the controller runs this 4-phase handshake:

```
wait DI1 == 1   →  line abs X Y  →  wait settle  →  DO1 = 1  →  wait DI1 == 0  →  DO1 = 0
```
At the end it optionally moves to the park position and sets DO2 = 1 (done).
*Export program listing* writes the exact command sequence for review.

* **PC test run** moves through all positions from the PC (no MCU). With the camera in *software trigger* mode it
  also captures, which makes it a full end-to-end test before the MCU is wired.
* **Stand-alone start (experimental):** installs a device trigger so a rising edge on a chosen DI restarts the stored
  sequence without the PC. Verify this with your controller firmware in Zaber Launcher.
* **Stream buffers are held in controller RAM**: after a power cycle, re-program (one click, or headless:
  `WellScan program myplate.wsp`).
* Each position takes 6 stream commands. If the controller rejects the program because the buffer is full, split the plate
  (select fewer wells), reduce the overlap, or use the area mode.

### 5 · Camera & acquisition
Open the camera, set exposure, gain, pixel format (Mono8 / Mono12), trigger input (default **Line1, rising edge**),
debounce and delay, and the status output (default **Line2 = ExposureActive**, so the MCU knows when the exposure has ended).
**Apply** also sets binning and ROI to match the optics model, so FOV and stitching stay consistent.

**Start acquisition** creates `<output>/<run>/` with `manifest.json` (all settings, the position list and the frame list) and
saves frame *N* as `NNNNN_<well>_r<row>_c<col>[_<channel>].tif`. Frame N is entry N of the frame list
(position × channel, in trigger order), because the MCU triggers exactly one frame per handshake.
Frames are written on a separate thread, so the camera buffers don't overflow.

### 6 · Stitch
Choose a run folder → **Stitch**. For each well:
1. Tiles are placed at their nominal stage positions (µm/pixel from the optics, after the orientation correction).
2. *Refine*: phase correlation on every overlapping pair, then a weighted least-squares solve for all tile offsets,
   which corrects stage repeatability and backlash errors. Featureless or unreliable overlaps are ignored and fall back to the stage position.
3. Feather blending, the well crop, and an optional circular mask.
4. Output: `stitched/A1.tif …` plus `overview.png` (a thumbnail montage in plate layout).

**Multi-channel runs:** tiles are registered on the *reference channel* (pick the one with the most structure, e.g.
brightfield). The other channels reuse those positions plus their channel offset, so all channels of a well stay pixel-aligned.
Output: `stitched/<channel>/A1.tif`, per-channel overviews, and `stitched/A1_channels.tif` (ImageJ/Fiji hyperstack,
C × Y × X, channel names as labels). If stage repeatability between passes is poor, enable *Register every channel separately*.

**Detect orientation from this run…** (Stitch tab) works out *Image rotation* and *Mirror* from the run itself.
It tries all 8 settings on the tiles of one well (the one with most tiles, or the first in *Wells*) and keeps the one
whose neighbouring tiles match. It also measures the real µm/pixel. *Apply* writes both into the project and the
run's manifest (backup `manifest.orig.json`); then press *Stitch*. It needs the raw tiles, a few overlapping tiles,
and some structure in the image (cells, an edge, or the well wall); a blank or saturated well gives no clear winner.
After moving the camera (e.g. from above to below the plate), set *Camera position*, **re-teach the calibration**
(A1, A12, H1), refocus, make a short scan of one well, and run this.
Headless: `WellScan orient <run_dir> [--well A1]`.

Headless: `WellScan stitch <run_dir> [--wells A1,B2] [--scale 0.5] [--no-refine]`.

### 7 · Time-lapse experiment
Repeat the plate scan every *interval* for a given *duration*, stitch every time point, and make videos.

**Well names.** Type a name into any well of the plate grid; a well left empty uses its location (shown in
grey) as name. Ctrl+V pastes a block copied from Excel; *Import/Export CSV* uses `well,name` lines (or a grid
with 1..12 as the header row). The names are saved in the project and used in the time stamp and the video file
names (`A1_Control.mp4`). The stitched images keep the location as file name (`A1.tif`), so analysis scripts
stay simple.

**Duration.** *Duration* (h) and *Interval* (minutes, start to start) give the number of time points
(`duration / interval + 1`, the first one at T+0). *Start delay* waits before the first one. The tab shows the
estimated scan time and disk use; if one scan takes longer than the interval, the next time point starts
immediately after it (late, and logged).

**Trigger.**
- *MCU via USB serial* (normal): program the XY sequence once (Program tab ①). At every time point the PC
  arms the stored sequence and sends `S` to the MCU; when all frames are in, it sends `X` so the MCU does not
  wait 60 s for another pass. Close the Arduino serial monitor: only one program can use the port.
- *MCU START button*: the PC arms and asks you to press START (for a few time points).
- *Simulate*: no MCU; the PC moves the stage and uses software triggers (tests).

The camera, stage, and filter wheel (one pass per channel) must be connected; all filter modes work.

**After every time point** (in the background, so the next time point is never delayed): stitch all wells,
optionally save time-stamped JPEG copies (`stitched/stamped/`), and optionally **delete the raw tiles**. Tiles
are only deleted when every well of that time point stitched; deleted time points cannot be re-stitched.

**Time stamp**: elapsed time `T+hh:mm` (`T+1d 02:30` after a day), date/clock time, and well name, in a
chosen corner and size. The stamp is drawn on video frames and JPEG copies, never into the stitched TIFFs
(those stay measurement data).

**Videos** (made when the experiment ends or is stopped): one video per well and one whole-plate video with all
scanned wells in plate layout. MP4 (mp4v) or AVI (MJPG); the frame rate is the playback speed. 16-bit images
use a fixed brightness scale per well, so videos don't flicker. *Make videos from an experiment folder…*
rebuilds them later with the current names, stamp, and video settings (e.g. after renaming wells).
Headless: `WellScan videos <experiment_dir>`.

Folder layout:
```
<output>/<experiment>/experiment.json      settings, well names, start/end of every time point
<output>/<experiment>/t0000/ t0001/ …      one run folder per time point (manifest, tiles, stitched/)
<output>/<experiment>/videos/              A1_Control.mp4 … plate.mp4  (multi-channel: videos/<channel>/)
```

## MCU

`mcu/wellscan_mcu/wellscan_mcu.ino` is a reference sequencer (Arduino API, easy to port). It implements the handshake above,
the camera trigger pulse, waiting for ExposureActive (or a fixed delay), timeouts, START button / serial `S`, and abort with `X`.

**Electrical:** check the IO specifications of your Zaber controller (input voltage range, output type) and of the
camera (Line1 is an opto-isolated input; Line2 is an opto-isolated output and needs a pull-up). Add level shifting or
optocouplers as needed, and connect the IO grounds as the manuals describe.

## Filter wheel notes

* **Per-position mode** needs the wheel as an axis of the XY controller. Filter positions in the stream are absolute
  angles: `angle of filter 1 + (n − 1) × angle between filters`. **Read spacing from wheel** fills in the device's
  `motion.index.dist`. Check with *Go* that each filter lands centred. Stream speeds are converted to native units per
  axis because a stream that mixes mm and degree axes has no common unit.
* **Per-pass mode** works with any Zaber filter wheel (`move index n`). It needs the PC for the whole run, which
  it is anyway, because it stores the images.
* Program size: per-position runs store about 7 commands per frame (positions × channels). For large plates with many
  channels, use the per-pass mode, which stores the XY sequence only once.
* Basler sequencer: programmed with one set per channel (exposure, gain), advancing on `ExposureActive` falling
  edge. The pylon camera emulator has no sequencer, so check the first run on the real a2A4504 (Fiji: per-channel
  brightness should match the exposures).

## Project layout

```
wellscan/core/      plate geometry, optics, calibration, scan planning, project file, stitching  (no hardware)
wellscan/hw/        Zaber stage + filter wheel (zaber-motion), Basler camera + sequencer (pypylon),
                    acquisition writer, multi-pass (one pass per channel) runner, MCU serial link,
                    time-lapse runner
wellscan/gui/       PySide6 GUI (one module per tab)
wellscan/app.py     entry point: GUI, or CLI sub-commands program | arm | points | stitch | videos
mcu/                MCU reference firmware
build_scripts/      Nuitka build
examples/           example projects (.wsp = JSON)
tests/              pytest: geometry, calibration, stitching accuracy, stream programs (incl. wheel moves),
                    multi-channel stitching/alignment, sequencer setup, emulated camera, multi-pass run
```
