#!/usr/bin/env python3
"""Web interface for generate_sheets.py.

    python webapp.py                  # then open http://127.0.0.1:5000
    python webapp.py --host 0.0.0.0   # reachable from other machines on the network
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import webbrowser
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

import generate_sheets as gs
import send_queue
import smb_share
import workspace

WEB_DIR = Path(__file__).resolve().parent / "web"
# Set by the Docker build to the git commit; shown in the page header.
VERSION = os.environ.get("CNC_RINGS_VERSION") or "dev"
MIME = {"svg": "image/svg+xml", "dxf": "application/dxf", "dwg": "application/acad", "zip": "application/zip",
        "gcode": "text/plain"}

app = Flask(__name__, static_folder=str(WEB_DIR), static_url_path="/static")


@app.errorhandler(ValueError)
def bad_request(exc: ValueError):
    return jsonify(error=str(exc)), 400


@app.get("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.get("/api/schema")
def schema():
    fields = [{"key": f.key, "default": f.default, "kind": f.kind, "group": f.group, "label": f.label,
               "help": f.help, "choices": list(f.choices), "minimum": f.minimum} for f in gs.FIELDS]
    return jsonify(fields=fields, filename_variables={**gs.FILENAME_VARIABLES, **gs.GCODE_FILENAME_VARIABLES}, fonts=gs.available_fonts(), dwg=gs.dwg_available(),
                   layers={name: colour for name, (_, colour) in gs.LAYERS.items()}, version=VERSION[:7])


@app.get("/api/presets")
def presets():
    return jsonify(gs.load_presets())


@app.get("/api/presets/export")
def export_presets():
    payload = json.dumps(gs.load_presets(), indent=2, ensure_ascii=False) + "\n"
    return Response(payload, mimetype="application/json",
                    headers={"Content-Disposition": 'attachment; filename="cnc-rings-presets.json"'})


@app.post("/api/presets/import")
def import_presets():
    """Merge presets from an exported file; presets with the same name are replaced."""
    data = request.get_json(force=True)
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("Not a presets file: expected an object of preset name -> settings")
    presets = gs.load_presets()
    for name, raw in data.items():
        if not str(name).strip():
            raise ValueError("A preset needs a name")
        settings, _ = gs.normalize_settings(raw)
        presets[str(name).strip()] = vars(settings)
    gs.save_presets(presets)
    return jsonify(presets)


@app.put("/api/presets/<path:name>")
def save_preset(name: str):
    name = name.strip()
    if not name:
        raise ValueError("A preset needs a name")
    settings, _ = gs.normalize_settings(request.get_json(force=True).get("settings"))
    presets = gs.load_presets()
    presets[name] = vars(settings)
    gs.save_presets(presets)
    return jsonify(presets)


@app.delete("/api/presets/<path:name>")
def delete_preset(name: str):
    presets = gs.load_presets()
    presets.pop(name, None)
    gs.save_presets(presets)
    return jsonify(presets)


def name_from_request(job: gs.Job, data: dict) -> str:
    raw_name = str(data.get("name") or "").strip()
    return gs.safe_name(raw_name) if raw_name else gs.default_name(job.codes)


def plates_from_request(job: gs.Job, data: dict) -> set[tuple[int, int]] | None:
    """The plates picked in the preview's selection mode as (row, column), or None outside that mode."""
    if data.get("plates") is None:
        return None
    try:
        plates = {(int(row), int(col)) for row, col in data["plates"]}
    except (TypeError, ValueError):
        raise ValueError("plates: expected a list of [row, column] pairs") from None
    return {(r, c) for r, c in plates if 1 <= r <= job.grid.rows and 1 <= c <= job.grid.cols}


def letters_from_request(data: dict) -> set[gs.Letter]:
    """The single letters picked on plates that are not picked whole, as (row, column, copy, letter)."""
    try:
        return {(int(row), int(col), int(copy), int(i)) for row, col, copy, i in data.get("letters") or []}
    except (TypeError, ValueError):
        raise ValueError("letters: expected a list of [row, column, copy, letter]") from None


def letter_cells(job: gs.Job) -> dict:
    """Where the letters are, for picking them in the preview: for each code the x range of its letters, measured
    from the middle of the text before rotating, and the middles of its copies from the plate's top left corner."""
    s = job.settings
    rect = (0.0, 0.0, s.plate_width, s.plate_height)
    return {"height": s.text_height, "angle": s.text_angle, "codes": {
        code: {"cells": [[round(a, 3), round(b, 3)] for a, b in shape.cells],
               "centres": [[round(x, 3), round(s.plate_height - y, 3)] for x, y in gs.text_centres(rect, shape.height, s)]}
        for code, shape in job.shapes.items()}}


def sheet_files_from_request(job: gs.Job, data: dict, name: str, fmt: str) -> tuple[int, dict[str, bytes]]:
    number = int(data.get("sheet") or 1)
    if not 1 <= number <= len(job.sheets):
        raise ValueError(f"There is no sheet {number}")
    plates = plates_from_request(job, data) if fmt == "gcode" else None
    letters = letters_from_request(data) if plates is not None else set()
    files = gs.sheet_files(job, job.sheets[number - 1], name, {fmt}, plates, letters)
    if not files and fmt == "gcode":
        raise ValueError("There is no G-code to export: tick Export for at least one of the G-code operations")
    return number, files


def job_from_request() -> tuple[gs.Job, dict]:
    data = request.get_json(force=True)
    settings, warnings = gs.normalize_settings(data.get("settings"))
    if settings.font not in gs.available_fonts():
        raise ValueError(f"Unknown font '{settings.font}'")
    codes = gs.parse_codes(data.get("codes", ""), settings.range_skip_letters)
    job = gs.build_job(codes, settings)
    job.warnings[:0] = warnings
    job.preset = str(data.get("preset") or "").strip()
    return job, data


def remember(job: gs.Job, data: dict, name: str, action: str) -> None:
    """Add an export to the code history."""
    workspace.record(str(data.get("codes", "")), job.codes, name, str(data.get("name") or "").strip(),
                     str(data.get("preset") or ""), vars(job.settings), action)


def other_staples(job: gs.Job, data: dict) -> tuple[str, gs.SimpleNamespace | None, list[gs.Shape]]:
    """The staple holes of another preset to show in the preview (staples_from), for using a stapled sheet again:
    the preset's name, its settings and the holes. A preset that no longer exists shows nothing."""
    name = str(data.get("staples_from") or "")
    raw = gs.load_presets().get(name)
    if raw is None:
        return "", None, []
    try:
        settings, _ = gs.normalize_settings(raw)
        return name, settings, gs.staples_of(settings, job.settings)
    except ValueError as exc:  # don't lose the preview over it
        job.warnings.append(f"Cannot show the staples of {name}: {exc}")
        return "", None, []


def snap_targets(job: gs.Job, sheet: gs.Sheet, extra: list[gs.Shape] | tuple = ()) -> dict:
    """What the measuring tool in the preview snaps to, in the preview's coordinates (Y down): points with
    what they are, and lines. extra: more holes to snap to."""
    s, g = job.settings, job.grid
    H = s.sheet_height
    points: list[tuple[float, float, str]] = [(x, y, "sheet corner") for x in (0, s.sheet_width)
                                              for y in (0, s.sheet_height)]
    points.append((s.sheet_width / 2, s.sheet_height / 2, "sheet centre"))
    points += [(g.x0 + c * g.plate_w, g.y0 + r * g.plate_h, "plate corner")
               for r in range(g.rows + 1) for c in range(g.cols + 1)]
    points += [(p.rect[0] + p.rect[2] / 2, p.rect[1] + p.rect[3] / 2, "plate centre") for p in sheet.plates]
    for shape in [*sheet.layers.get("STAPLES", []), *extra]:
        if isinstance(shape, gs.Circle):
            points.append((*shape.center, "hole centre"))
        elif isinstance(shape, gs.Slot):
            (ax, ay), (bx, by) = shape.a, shape.b
            points += [((ax + bx) / 2, (ay + by) / 2, "slot centre"), (ax, ay, "slot end"), (bx, by, "slot end")]
    lines = [(0, 0, s.sheet_width, 0), (s.sheet_width, 0, s.sheet_width, H), (s.sheet_width, H, 0, H), (0, H, 0, 0)]
    lines += [(*line[0], *line[-1]) for shape in sheet.layers.get("GRID", []) for line in shape.lines]
    return {"points": [[round(x, 4), round(H - y, 4), kind] for x, y, kind in points],
            "lines": [[round(x1, 4), round(H - y1, 4), round(x2, 4), round(H - y2, 4)] for x1, y1, x2, y2 in lines]}


@app.post("/api/generate")
def generate():
    job, data = job_from_request()
    other_name, other, holes = other_staples(job, data)
    height = job.settings.sheet_height
    name = name_from_request(job, data)
    sheets = []
    for sheet in job.sheets:
        plates = [{"row": p.row, "col": p.col, "code": p.code, "skipped": p.skipped,
                   "x": p.rect[0], "y": height - p.rect[1] - p.rect[3], "w": p.rect[2], "h": p.rect[3]}
                  for p in sheet.plates]
        sheets.append({"number": sheet.number, "svg": gs.sheet_svg(sheet, job.settings, xml_declaration=False),
                       "plates": plates, "codes": sum(p.code is not None for p in sheet.plates),
                       "files": {"filename_gcode": gs.gcode_filenames(job, sheet, name),
                                 "filename_drawing": [gs.drawing_stem(job, sheet, name) + ".svg"]},
                       "holed": [[p.row, p.col] for p in gs.plates_hit(sheet, holes)],
                       "snap": snap_targets(job, sheet, holes)})
    staples = None
    if other:
        boxes = [(*gs.shape_bbox(hole), hole.radius) for hole in holes]
        staples = {"name": other_name, "sheet": {"width": other.sheet_width, "height": other.sheet_height},
                   # x, y (down), width, height, corner radius
                   "holes": [[round(v, 4) for v in (x0, height - y1, x1 - x0, y1 - y0, r)]
                             for x0, y0, x1, y1, r in boxes]}
    ox, oy = gs.gcode_origin(job.settings)
    return jsonify(sheets=sheets, warnings=job.warnings, stats=job.stats, other_staples=staples, letters=letter_cells(job),
                   sheet={"width": job.settings.sheet_width, "height": height},
                   origin={"x": ox, "y": height - oy, "name": gs.ORIGIN_NAMES[job.settings.gcode_origin]},
                   name=gs.default_name(job.codes))


@app.post("/api/download")
def download():
    job, data = job_from_request()
    name = name_from_request(job, data)
    fmt = data.get("format", "zip")
    if fmt == "zip":
        formats = {"svg", "dxf", "gcode"} | ({"dwg"} if data.get("dwg") and gs.dwg_available() else set())
        payload, filename = gs.zip_files(gs.job_files(job, name, formats)), f"{gs.export_name(job, name)}.zip"
        remember(job, data, name, "All sheets (.zip)")
    elif fmt in ("svg", "dxf", "dwg", "gcode"):
        number, files = sheet_files_from_request(job, data, name, fmt)
        selected = fmt == "gcode" and data.get("plates") is not None
        label = "G-code" if fmt == "gcode" else fmt.upper()
        remember(job, data, name, f"{label} sheet {number}" + (" (selected plates)" if selected else ""))
        if len(files) == 1:
            filename, payload = next(iter(files.items()))
        else:  # one G-code file per tool
            suffix = "_selected" if selected else ""
            payload, filename, fmt = gs.zip_files(files), f"{gs.drawing_stem(job, job.sheets[number - 1], name)}_gcode{suffix}.zip", "zip"
    else:
        raise ValueError(f"Unknown format '{fmt}'")
    return Response(payload, mimetype=MIME[fmt], headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/smb")
def smb_settings():
    return jsonify(smb_share.public_config(smb_share.load_config()))


@app.put("/api/smb")
def save_smb_settings():
    config = smb_share.merge_config(request.get_json(force=True), smb_share.load_config())
    smb_share.save_config(config)
    send_queue.settings_changed()
    return jsonify(smb_share.public_config(config))


@app.post("/api/smb/test")
def test_smb():
    """Try the settings in the form (not yet saved) with the saved password unless a new one is typed."""
    config = smb_share.merge_config(request.get_json(force=True), smb_share.load_config())
    return jsonify(message=smb_share.test(config))


@app.post("/api/smb/send")
def send_smb():
    """Send the G-code of the sheet on screen to the CNC share, through the queue: when the share is offline
    the files wait there until it answers."""
    config = smb_share.load_config()
    if not smb_share.public_config(config)["configured"]:
        raise ValueError("Set up the CNC share first: it needs at least a server and a share name")
    job, data = job_from_request()
    name = name_from_request(job, data)
    number, files = sheet_files_from_request(job, data, name, "gcode")
    selected = " (selected plates)" if data.get("plates") is not None else ""
    job_id = send_queue.enqueue(files, f"{name} sheet {number}{selected}")
    remember(job, data, name, f"Sent to CNC sheet {number}{selected}")
    send_queue.deliver(manual=True)
    waiting = next((j for j in send_queue.jobs() if j["id"] == job_id), None)
    if waiting is None:
        return jsonify(sent=[smb_share.unc(config, filename) for filename in files])
    reason = waiting["error"] or f"{config['server']} does not answer on port {config['port']}"
    return jsonify(queued=list(files), reason=reason, queue=send_queue.status())


@app.get("/api/smb/queue/<job_id>/<path:name>")
def smb_queue_file(job_id: str, name: str):
    return Response(send_queue.read_file(job_id, name), mimetype="text/plain")


@app.get("/api/smb/queue")
def smb_queue():
    return jsonify(send_queue.status())


@app.post("/api/smb/queue/send")
def send_smb_queue():
    send_queue.deliver(manual=True)
    return jsonify(send_queue.status())


@app.delete("/api/smb/queue/<job_id>")
def remove_from_smb_queue(job_id: str):
    send_queue.remove(job_id)
    return jsonify(send_queue.status())


@app.post("/api/gcode")
def gcode_of_sheet():
    """The G-code of the sheet on screen as text, for the G-code viewer."""
    job, data = job_from_request()
    _, files = sheet_files_from_request(job, data, name_from_request(job, data), "gcode")
    return jsonify(files={name: payload.decode("ascii") for name, payload in files.items()})


# The workspace shared by every device, and the code history.

@app.get("/api/workspace")
def get_workspace():
    """The shared workspace. With ?since=VERSION and nothing newer, only the version numbers, so the browsers
    can check often without sending the whole form each time."""
    data = workspace.load_workspace()
    out = {"version": data["version"], "client": data["client"], "history": workspace.history_version()}
    since = request.args.get("since", type=int)
    if since is None or data["version"] != since:
        out["state"] = data["state"]
    return jsonify(out)


@app.put("/api/workspace")
def put_workspace():
    body = request.get_json(force=True)
    data = workspace.save_workspace(body.get("state"), body.get("client", ""))
    return jsonify(version=data["version"], history=workspace.history_version())


@app.get("/api/history")
def history():
    return jsonify(entries=workspace.load_history(), version=workspace.history_version())


@app.delete("/api/history/<entry_id>")
def remove_history(entry_id: str):
    workspace.remove(entry_id)
    return jsonify(entries=workspace.load_history(), version=workspace.history_version())


@app.delete("/api/history")
def clear_history():
    workspace.clear()
    return jsonify(entries=[], version=workspace.history_version())


# The files on the CNC share. Paths are relative to the share, with / between folders.

@app.get("/api/smb/files")
def smb_files():
    config = smb_share.load_config()
    folder = smb_share.clean_path(config["folder"])  # where Send to CNC writes
    path = request.args.get("path")
    if path is None:  # first look: that folder, or the top of the share until the first send makes it
        try:
            entries = smb_share.list_folder(config, folder)
            path = folder
        except smb_share.Unreachable:
            raise
        except ValueError:
            path, entries = "/", smb_share.list_folder(config, "/")
    else:
        path = smb_share.clean_path(path)
        entries = smb_share.list_folder(config, path)
    return jsonify(path=path, entries=entries, share=smb_share.unc({**config, "folder": ""}), folder=folder)


@app.get("/api/smb/file")
def smb_file():
    return Response(smb_share.read_file(smb_share.load_config(), request.args.get("path", "")), mimetype="text/plain")


@app.post("/api/smb/folder")
def smb_make_folder():
    smb_share.make_folder(smb_share.load_config(), request.get_json(force=True).get("path", ""))
    return jsonify(ok=True)


@app.post("/api/smb/rename")
def smb_rename():
    data = request.get_json(force=True)
    return jsonify(path=smb_share.rename(smb_share.load_config(), data.get("path", ""), data.get("name", "")))


@app.post("/api/smb/move")
def smb_move():
    data = request.get_json(force=True)
    smb_share.move(smb_share.load_config(), list(data.get("paths") or []), data.get("to", ""))
    return jsonify(ok=True)


@app.post("/api/smb/delete")
def smb_delete():
    smb_share.delete(smb_share.load_config(), list(request.get_json(force=True).get("paths") or []))
    return jsonify(ok=True)


def main() -> None:
    """Serve with waitress, or with Flask's development server for --debug. Either way the thread that
    delivers the CNC queue runs alongside."""
    ap = argparse.ArgumentParser(description="Web interface for the ring sheet generator.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--open", action="store_true", help="open the page in a browser")
    ap.add_argument("--debug", action="store_true", help="restart when the code changes, show errors in the browser")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("smbprotocol").setLevel(logging.WARNING)  # logs every SMB message otherwise
    restarted = os.environ.get("WERKZEUG_RUN_MAIN")  # set in the process --debug restarts on code changes
    if args.open and not restarted:
        webbrowser.open(f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}")
    if not args.debug:
        import waitress

        send_queue.start()
        waitress.serve(app, host=args.host, port=args.port)
    else:
        if restarted:  # the process that serves, not the one watching the files
            send_queue.start()
        app.run(host=args.host, port=args.port, debug=True)


if __name__ == "__main__":
    main()
