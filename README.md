# cnc-rings

Generates CNC engraving sheets for colour rings. Each code gets its own plate, a strip that is later cut out and rolled into a ring, with the code engraved 3 or 4 times. Straight lines separate the plates. Some plates are left empty so the sheet can be stapled down, and there are more staple holes in the margin around the sheet.

The output is one SVG and one DXF file per sheet, plus ready-to-run [G-code](#g-code). The SVG and DXF have four layers, so CAM software (VCarve, FreeCAD, …) can give each one its own toolpath:

| Layer     | Contents                                                     | Typical toolpath             |
|-----------|--------------------------------------------------------------|------------------------------|
| `TEXT`    | Codes in a single-line font (open strokes, not outlines)     | Engrave on the line          |
| `GRID`    | Straight lines between the plates, including the outer frame | Engrave or V-groove on line  |
| `STAPLES` | Staple holes around the edge and in the skipped plates       | Drill (circles) / pocket     |
| `SHEET`   | Sheet outline, used only as a reference                      | none                         |

Units are mm. The origin is the bottom-left corner of the sheet, with X to the right and Y up. Rows count from the bottom and columns from the left, both starting at 1.

## Setup (Python 3.10+)

To run it from the code, see [Development](#development). To run it on a Raspberry Pi or another computer that should update by itself, see [Running it on a Raspberry Pi or any other computer](#running-it-on-a-raspberry-pi-or-any-other-computer). The short version:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## Web interface

```sh
.venv/bin/python webapp.py --open        # http://127.0.0.1:5000
.venv/bin/python webapp.py --host 0.0.0.0  # reachable from the workshop PC
```

- Paste codes or ranges (`PL37..PM02`). The preview updates as you type.
- Pick a preset, adjust settings, and use **Save preset…** to store the result in `presets.json`, e.g. one preset per species or ring size. **Export** downloads all presets as a file, and **Import…** adds the presets from such a file, for example to copy them to another machine.
- **Sheet colour** and **Text colour** set how the preview looks, for example white paint on black acrylic. They are saved with the preset, and the files keep their own layer colours.
- **Margins:** *Minimum margin* applies to every edge, with the plates centred on the sheet. Fill in *Left*, *Right*, *Top* or *Bottom margin* to give an edge its own, for example to use the rest of a partly used sheet or to put different ring types on one sheet. With one of two opposite sides filled in, the plates start exactly that far from that edge; with both, they are centred between them. Set *Columns* and *Rows* to 0 to fill the space that is left.
- Click a plate in the preview to skip it for staples, or fill in rows × columns under *Skipped plates*.
- **Show staples of** (below the preview) also shows the staple holes of another preset, in purple, for using a sheet again that was stapled for other rings. Plates with such a hole are marked and their codes listed, so you can skip them. When the sheets differ in size, they are lined up at the G-code origin corner. **Measure** snaps to these holes too. They are only in the preview: the files don't change.
- Scroll to zoom, drag to pan, double-click to fit.
- **Measure** (or the M key) measures distances on the sheet, for example from a corner to a staple hole:
  - **Snapping:** the cursor snaps to sheet and plate corners, plate centres, staple hole and slot centres, and slot ends. Away from those, it snaps onto the grid lines and sheet edges. Hold Shift for a free point.
  - **Measuring:** pointing shows the position as the G-code has it: measured from the G-code origin (X0 Y0, the green square in the preview), with Y up. With the origin top-left, Y is negative on the sheet. Click two points to get the distance, Δx and Δy. Dragging still pans and scrolling still zooms.
  - **Esc** clears the measurement; Esc again turns the tool off.
- Download the SVG, DXF or G-code of the sheet on screen, or a zip of all sheets. The zip also contains `*_plates.csv`, which lists the sheet, row and column of each code, and `*_settings.json`.

### File names

The names are made from two patterns under *File names*, one for G-code and one for SVG, DXF and DWG, which are saved with the preset. The names the files of the sheet on screen will get are shown below each pattern.

- **Variables** go between braces, like `{preset}` or `{depth}`. Open *Variables* below the pattern for the list with explanations, and click one to put it in at the cursor. The sheet, codes, plate size and date are available for all files; the tool, spindle speed, feed, plunge rate and depths only for G-code.
- **Example:** `{preset}_{name}_{ops}_{depth}mm_F{feed}_S{rpm}` gives `sildemake_AA01-AA99_text_0.45mm_F1000_S8000.ngc`.
- **Several values:** when text and grid share a file but not their settings, both values are in the name: `0.2+0.7`.
- **Empty variables** are left out together with the separator before them.
- **Characters:** names only contain plain letters, digits and `_ . + -`, which every controller can show, so `å` becomes `a` and a space `_`.
- **Keeping files apart:** if the pattern leaves them out, the sheet number is added when there are several sheets, the file number when two tools would get the same name, and `selected` for files made with **Select plates**.

### Carrying on from another device

Every computer, phone or tablet that opens the same installation shares one workspace: the codes, file name, preset, settings, the sheet on screen, and the rings picked under **Select plates**. Changes are saved on the server as you make them, and every open page picks up the newest version within a few seconds, and again as soon as it is brought back to the front. So you can set up a run on the workshop PC and finish it on your phone. Zoom, pan and the measuring tool stay per device.

- **The last change wins.** If two devices edit at the same time, the one that changed something last is what both end up showing.
- **Where it is kept:** `workspace.json` in the data folder (the Docker volume, or the repo folder when you run from the code). Each browser also keeps its own copy, used when the server can't be reached.

### Code history

**History…** next to *Codes* lists the codes that were downloaded or sent to the CNC, newest first, from every device using the installation:

- **Entries:** each one shows the file name, how many codes and which, when, the preset, and what was done with them (e.g. *G-code sheet 2*, *Sent to CNC sheet 1*). Downloading several files of the same codes with the same settings updates one entry rather than adding a new one each time.
- **Finding a code:** the search box also finds codes inside ranges, so searching `PL51` finds the run `PL37..PM02`.
- **Using an entry:** **Use codes** puts the codes and file name back in the form. **Use with settings** also restores the settings they were made with.
- **Cleaning up:** **Remove** deletes one entry, and **Clear history** all of them, on every device. The newest 200 entries are kept, in `history.json` in the data folder.

## Command line

```sh
.venv/bin/python generate_sheets.py -p "PL series 40x115 (photo)" PL37..PM02
.venv/bin/python generate_sheets.py -p "PL series 40x115 (photo)" -f codes.txt -s copies=3 -s skip_cells=2:5,2:10
.venv/bin/python generate_sheets.py -c output/svaner_PL37-PM02_settings.json   # repeat an earlier run exactly
.venv/bin/python generate_sheets.py --list-settings                      # every setting with its default
```

Settings are applied in this order: defaults, then the preset (`-p`), then the JSON file (`-c`), then each `-s KEY=VALUE`. Files go to `output/` unless you pass `-o`.

**Codes** are separated by new lines, commas or spaces. A range counts like an odometer, so `PL98..PM01` gives PL98, PL99, PM00, PM01. `PL98-PM01` also works when both ends have the same pattern of letters and digits. The *Letters left out of ranges* setting (e.g. `IOQ`) skips letters that are easy to confuse.

When there are more codes than free plates, extra sheets are created.

## Running it on a Raspberry Pi or any other computer

Each push to `main` runs the tests in GitHub Actions. If they pass, the workflow builds a Docker image for amd64 (ordinary PCs), arm64 (Pi 3/4/5 and Apple Silicon on a 64-bit OS) and arm/v7 (Pi 2/3/4 on a 32-bit OS), and publishes it as `ghcr.io/smolvarsmyr/cnc-rings`. Every machine running `compose.yaml` checks for a new image every 15 minutes and switches to it by itself. The Pi 1 and Pi Zero (first model) are not supported.

**Setting up a machine:**

1. Install Docker.
   - Raspberry Pi / Linux: `curl -fsSL https://get.docker.com | sh`, then `sudo usermod -aG docker $USER` and log in again.
   - Windows / macOS: install [Docker Desktop](https://www.docker.com/products/docker-desktop/) and turn on *Start Docker Desktop when you sign in*.
2. Make a folder, put [`compose.yaml`](compose.yaml) in it, and run `docker compose up -d` in that folder.
3. Open `http://<machine-name-or-ip>/`. The version (git commit) is shown next to the title.

The app and the updater start again whenever Docker starts, so after a reboot everything comes back by itself.

**Settings:** copy [`.env.example`](.env.example) to `.env` next to `compose.yaml` to change the port (`PORT`, default 80), how often the updater checks for a new version (`UPDATE_INTERVAL`), or to pin a version (`TAG=sha-<commit>`). Then run `docker compose up -d` again.

**Presets** are kept in a Docker volume, outside the image, so updates never touch them. To move them to another machine, use **Export** and **Import…** in the web interface.

**Useful commands** (run them in the folder with `compose.yaml`):

```sh
docker compose logs -f app       # what the app is doing
docker compose logs -f updater   # when it last updated
docker compose pull && docker compose up -d   # update now instead of waiting
docker compose down              # stop (presets are kept)
```

**Rolling back:** every build is also tagged with its commit, e.g. `sha-dc74554`. To run an older build, set `TAG=sha-dc74554` in `.env` and run `docker compose up -d`. To follow `main` again, remove the line.

## Development

Day-to-day work happens on the `dev` branch, running the app straight from the code. Nothing reaches the machines until `dev` is merged into `main`.

### Running from the code

You need Python 3.10 or newer and git. The commands are for Linux, macOS and a Raspberry Pi. On Windows, use `.venv\Scripts\python` wherever it says `.venv/bin/python`, and `.venv\Scripts\pytest` for `.venv/bin/pytest`.

```sh
git clone https://github.com/smolvarsmyr/cnc-rings.git
cd cnc-rings
git switch dev

python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt   # the app's packages plus pytest

.venv/bin/python webapp.py --debug --open
```

This opens the web interface at http://127.0.0.1:5000.

- **Restarts:** with `--debug`, the server restarts by itself when you save a Python file, and errors are shown in the browser. Changes to `web/` (HTML, CSS, JS) only need a page reload.
- **Other devices:** add `--host 0.0.0.0` to open the app from another device on the network, at `http://<this-computer>:5000`. Leave out `--debug` when you do that, because the debug page lets anyone who can reach it run code.
- **Command line:** `.venv/bin/python generate_sheets.py ...` works the same way (see [Command line](#command-line)), and writes to `output/`.
- **Requirements:** if `requirements.txt` changes after a pull, run the `pip install` line again.

**Presets while developing:**
- **Where they go:** saved presets go to `presets.json` in the repo folder, which git ignores. Until you save the first preset, the app shows `presets.default.json`.
- **Changing the defaults:** to make your presets the defaults for new installations, copy `presets.json` over `presets.default.json` and commit it.
- **Another folder:** set `CNC_RINGS_DATA=/some/folder` to keep presets somewhere else.

### Tests

```sh
.venv/bin/pytest
```

The tests generate sheets from every default preset and check the SVG, DXF and web API. They also run every G-code file through a simulator that checks the safety rules: no sideways rapid moves below the safe height, no rapid moves into uncut material, and never going down faster than the plunge rate. Run them before merging. They are also what stops a broken version from being released.

### From `dev` to the machines

1. Commit to `dev` and push it with `git push -u origin dev` (later pushes just `git push`). Nothing is built or deployed.
2. When it is ready, open a pull request from `dev` to `main` on GitHub. The tests run on the pull request.
3. Merge it. The push to `main` builds and publishes a new image, and every machine picks it up within `UPDATE_INTERVAL` (15 minutes by default).

## The photo preset

`PL series 40x115 (photo)` is a copy of the sheet in the reference photo: 600 × 600 mm sheet, 14 × 5 plates of 40 × 115 mm, 4 copies per plate, plates 2:5, 2:10, 4:5 and 4:10 skipped, and 4 pairs of staple holes on each edge. I estimated the sizes from a photo taken at an angle, so check them against a real sheet before cutting and save the corrected values with **Save preset…**.

## G-code

The app can also write G-code directly, so you don't need the CAM step. There is one file per tool and sheet, numbered in the order to run them:

```
svaner_PL37-PM02_sheet01_1_staples_T1.ngc        staple holes, 4 mm end mill
svaner_PL37-PM02_sheet01_2_text+grid_T2.ngc      codes and grid lines, 60° V-bit
```

The settings are in the folded *G-code* groups at the bottom of the form, and they are saved with presets. The defaults are for cast acrylic:

| Operation | Tool | Speed | Feed / plunge | Depth |
|---|---|---|---|---|
| Staple holes | T1, 4 mm 2-flute end mill | 16000 rpm | 1500 / 300 mm/min | 2.5 mm, 1 mm per pass |
| Text | T2, 60° V-bit, 0.7 mm tip | 18000 rpm | 1000 / 300 mm/min | 0.2 mm |
| Grid lines | T2, the same V-bit | 18000 rpm | 1000 / 300 mm/min | 0.7 mm |

The origin (top-left), the 5 mm safe height, the 22.5° ramps and the depths come from the MillMage setup the sheets were cut with before. Text and grid share tool 2, so they end up in one file. The 4 mm end mill is wider than the 3.5 mm slots in the skipped plates of the photo preset, so the app warns that those come out too big. Make the slots at least 4 mm wide, or use a smaller end mill for them.

In acrylic, melted chips are a sign that the feed is too low for the spindle speed (too little chip load). Raise the feed or lower the speed rather than the other way round.

- **G-code:** settings for the whole machine. These are the safe height for all moves between cuts, the height the tool rapids down to before it slows to the plunge rate, where X0 Y0 is (any corner of the sheet or its centre, shown as a green square in the preview; Z0 is always the top of the material), the ramp angle, the milling direction, the spindle spin-up wait, an optional park position, and the file extension.
- **One group per operation** (staple holes, text, grid lines) with *Export*, a tool number and description, spindle speed, feed and plunge rate, depth and depth per pass. Operations with the same tool number go into the same file. Untick *Export* to leave an operation out. A spindle speed of 0 leaves out the spindle commands, for a router you switch on by hand.

How each operation is cut:

- **Text and grid lines** are followed on the line. Each line ramps in along its first segment, and with several passes it goes back and forth without lifting.
- **Text order** (*Order* under *G-code: text*): **plate by plate** (the default) finishes one plate, so one ring, before starting the next. **Row by row** engraves one row of plates at a time. Both start at the bottom row and work up, going back and forth along the rows. **Free** takes the shortest way over the whole sheet.
- **Pauses** (*Pause after every … plates* under *G-code: text*, 0 = off): after that many plates the tool lifts to the pause height (default 20 mm), the spindle stops for the pause length, and then it starts again with the spin-up wait. This lets the bit and the spindle cool, for example against plastic melting onto the bit. Turn on *Wait for Start after a pause* to add an M0, so the machine waits for you to press Start, for example to clean the bit. A pause never splits a plate, comes at the end of a row with row by row, and never comes after the last plate.
- **Staple holes** as wide as the tool are drilled with pecks. Slots as wide as the tool are cut along their length. Wider holes are milled out from the middle to the edge, with a helix into round holes and a ramp into slots. The *Tool diameter* setting decides which method is used. A warning appears if the tool is wider than a hole.
- The tool never goes down faster than the plunge rate, also on ramps and helixes. All moves between cuts are at the safe height.

The files use only common G-code (G0/G1/G2/G3, M3/M5, G4, M30, comments in parentheses), which runs on GRBL, LinuxCNC, Mach3/4 and UCCNC. Controllers differ in how they read the wait after starting the spindle (G4): GRBL, LinuxCNC and UCCNC take `G4 P` in seconds, Fanuc-style controllers such as DDCS take it in milliseconds (`G4 P3` waits 3 ms). Pick the one that fits under *G-code → Wait command*. The header gives the estimated cutting time. **Check new settings in a simulator such as [NC Viewer](https://ncviewer.com) or with an air cut before cutting a sheet.**

### G-code for some of the rings

To engrave some rings again (one that went wrong, or a few codes from an earlier sheet), turn on **Select plates** under the preview:

- **Picking rings:** click a ring to pick it or drop it, or use **Select all** and **Select none**. Drag a box over a block of rings to pick them. If every ring in the box is picked already, the box drops them instead, so after **Select all** you can drag out the rings you don't want. Holding Shift while dragging always drops. While you drag, green shows rings that will be picked and red rings that will be dropped. In this mode, right- or middle-drag pans. Picked rings are green. Skipped and empty plates have no ring and can't be picked. Esc, or the button again, leaves the mode.
- **Single letters:** switch from **Rings** to **Letters** to pick letters one by one, for example one that came out badly. Click a letter or drag a box over several; zoom in first if they are small. For a whole ring, click beside its text or Shift-click it, or switch back to **Rings**. Both can be mixed: what is picked stays when you switch. A ring with all its letters picked counts as a whole ring.
- **What it changes:** while the mode is on, **G-code**, **View G-code** and **Send to CNC** cover only the picked rings of the sheet on screen.
  - **Contents:** their text, and their plate outlines instead of the whole grid. An edge two picked rings share is cut once, and edges in a line are joined into one cut.
  - **Single letters** are engraved without the outline of their plate. With only letters picked there are no grid lines at all.
  - **Staple holes** are left out, because they are already drilled.
  - **File names** are those of the full export with `_selected` added, e.g. `svaner_PL37-PM02_sheet01_2_text+grid_T2_selected.ngc`. The header of each file lists the rings it contains, and for single letters the copy (1 = top) and which letters: `PL37 [1:1] copy 2 = _L_7`.
- **All sheets (.zip)** always contains the full sheets.

### Viewing G-code

**View G-code** (next to the downloads) opens the G-code of the sheet on screen in a viewer, so you can check it before sending. The same viewer opens files on the CNC share and files waiting in the queue:

- **Top** and **3D** views. Scroll to zoom and double-click to fit. In the top view drag to pan; in 3D, drag to turn and Shift-drag to pan.
- **Lines:** cuts are drawn in colour from light (shallow) to purple (deep), and rapid moves (G0) as red dashes. The green square and the axes mark X0 Y0.
- **Simulation:** **Play** runs the program in real time at the chosen speed (1× to 500×), timed from the feed rates in the file, with rapids at 3000 mm/min. The slider jumps anywhere, and ◀ ▶ (or the arrow keys) step one line. The G-code around the tool is shown with the current line marked; click a line to jump there.
- **Any CAM's files:** it reads G0–G3 (arcs with I J or R), G90/G91 and G20/G21, so files from MillMage, VCarve or Fusion work as well.

### Files on the CNC share

**CNC files** shows what is on the share, starting in the folder Send to CNC writes to:
- **Browse:** click a folder to open it, and the path at the top to go back.
- **Change:** **New folder**, **Rename**, **Delete** (a folder is deleted with everything in it), and **Move to…** for the ticked files. You can also drag files onto a folder, or onto a part of the path at the top.
- **View** opens a G-code file in the viewer.

### Sending G-code to the CNC computer

**Send to CNC** copies the G-code of the sheet on screen straight to a shared folder on the computer or controller that runs the machine. It replaces files with the same name. It works with SMB1 as well as SMB2/3, because the Samba servers built into CNC controllers often only speak SMB1. Set up the share with **CNC share…** next to it:

| Setting | Example | |
|---|---|---|
| Server | `192.168.1.201` | IP address of the computer or controller with the share. When the app runs in Docker, use the IP address, because computer names often don't resolve inside a container. A whole address such as `192.168.1.201/cncdisk` or `\\192.168.1.201\CNCDISK\rings` also works, and fills in the share and folder. |
| Share | `CNCDISK` | The share name. If the name is wrong, **Test connection** lists the shares the server has. |
| Folder in the share | `rings` | Optional. The folder is created on the first send. |
| Username / Password | `cnc` | A Windows (or Samba) account that may write to the share. Leave both empty for guest access, which CNC controllers often use. For a domain account, use `DOMAIN\user`. |
| Port | `445` | Only change it if the server uses a different port. |

**Test connection** logs in and checks the share and the folder without saving anything. Error messages say what is wrong: wrong password, no such share, server unreachable, or no write access.

**When the CNC computer is off,** the files wait in a queue:
- **Every send is queued first.** If the share answers, the files are delivered straight away. If not, they stay in the queue, which is kept in `queue/` in the data folder, so it survives a restart.
- **The queue is checked every 5 minutes** while anything is waiting, and once when the app starts. The check opens a connection to the share's port (445) rather than sending a ping, because Windows blocks ping by default and the open port is what matters.
- **Delivery is oldest first,** as soon as the share answers. Sending the same sheet again replaces its waiting copy.
- **Toolbar:** while anything is waiting, an **n waiting** button and a **Send now** button appear next to **Send to CNC**. **n waiting** opens the queue, where you can see when it was last checked, look at the files in the viewer, remove a send, or press **Send now**.
- **Retries pause on other errors.** If delivery fails with a wrong password or missing write access, automatic retries stop, because Windows can lock an account after repeated failed logins. They resume when you save the share settings or press **Send now**.
- **Docker logs:** `docker compose logs app` shows a line for every send the queue delivers.

On the Windows computer, share a folder as follows:
1. Right-click the folder → *Properties* → *Sharing* → *Advanced Sharing*.
2. Tick *Share this folder*.
3. Under *Permissions*, give the user *Change* access.

It's best to use a separate local user that can only reach this share.

**Where the settings are kept:**
- **Per installation:** the share settings belong to the installation, not to a preset, so exporting presets never includes them.
- **Location:** they are saved in `smb.json` in the data folder. That's the Docker volume, or the repo folder when you run from the code, where git ignores it.
- **Password:** it is stored there **in plain text** and is never sent back to the browser. To keep it, leave the password field empty when you change other settings.
- **Who can use it:** the web interface has no login, so anyone who can open it can send files to the share or change these settings.

## DWG

DXF is the format VCarve and FreeCAD import most reliably. DWG export works only when the [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter) is installed. Once it is, a DWG button appears in the web interface and `--formats svg,dxf,gcode,dwg` works on the command line.

## Fonts

Fonts live in `fonts/`, and every `.json` or `.svg` file there shows up in the font list. The default `hershey_sans.json` is the Hershey Simplex single-line font. *Width scale* condenses it to fit narrow plates.

To make your own font, either:

- **JSON:** each glyph is a list of polylines in font units, with Y up and the baseline at 0. `cap_height` is the height of the capital letters, and the *Text height* setting scales it.

  ```json
  {
    "name": "My ring font",
    "cap_height": 100,
    "glyphs": {
      "L": {"advance": 60, "strokes": [[[10, 100], [10, 0], [55, 0]]]}
    }
  }
  ```

- **SVG font:** this is the format of Inkscape's *Hershey Text* extension, so you can draw the glyphs in Inkscape and save them as an SVG font. Curves are flattened into short line segments.

`tools/export_hershey.py` converts other Hershey fonts to the JSON format. It needs `pip install Hershey-Fonts`.

## Files

- `generate_sheets.py`: layout, SVG/DXF/G-code output, CLI. The settings list (`FIELDS`) also builds the web form.
- `stroke_font.py`: loads single-line fonts and lays out text.
- `webapp.py` and `web/`: the web interface (Flask).
- `smb_share.py`: sending G-code to a Windows or Samba share (pysmb, SMB1 and SMB2), and browsing and managing its files.
- `web/viewer.js`: the G-code viewer and simulation.
- `workspace.py`: the workspace shared between devices, and the code history.
- `send_queue.py`: the queue that holds G-code while the share is offline, and the thread that delivers it.
- `presets.default.json`: the presets a new installation starts with. Saved presets go to `presets.json`.
- `tests/`: smoke tests that gate every release.
- `Dockerfile`, `compose.yaml`, `.github/workflows/release.yml`: building, publishing and running the image.
