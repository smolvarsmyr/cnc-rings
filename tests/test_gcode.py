"""G-code checks. A small simulator follows every move and asserts the rules that keep the machine safe."""

import io
import math
import re
import zipfile

import pytest

import generate_sheets as gs
import webapp

PRESET = "PL series 40x115 (photo)"


def make_job(codes="PL37..PM02", **overrides):
    raw = {**gs.load_presets(gs.DEFAULT_PRESETS_FILE)[PRESET], **overrides}
    settings, _ = gs.normalize_settings(raw)
    return gs.build_job(gs.parse_codes(codes), settings)


def gcode_files(job):
    return {name: data.decode("ascii") for name, data in gs.sheet_gcode(job, job.sheets[0], "t", "test").items()}


def simulate(program, s, plunge):
    """Run a program and check it. Returns the moves as (code, start, end) in work coordinates."""
    lines = program.splitlines()
    assert lines[-1] == "M30"
    assert "G21" in next(line for line in lines if not line.startswith("("))
    pos = {"X": None, "Y": None, "Z": None}
    feed = None
    deepest = {}  # (x, y) -> lowest Z cut there, so rapids may only go back down into holes already cut
    moves = []
    for line in lines:
        if line.startswith("("):
            continue
        words = re.findall(r"([A-Z])(-?[\d.]+)", line)
        letters = dict(words)
        if "F" in letters:
            feed = float(letters["F"])
        if not (letters.get("G") in ("0", "1", "2", "3") and line.startswith("G")):
            continue
        code = int(letters["G"])
        start = dict(pos)
        for axis in "XYZ":
            if axis in letters:
                pos[axis] = float(letters[axis])
        if code == 0:
            if pos["X"] != start["X"] or pos["Y"] != start["Y"]:
                assert start["Z"] is not None and start["Z"] >= s.gcode_safe_z - 1e-9, f"rapid sideways while low: {line}"
            if pos["Z"] < s.gcode_plunge_z - 1e-9:
                assert pos["Z"] > deepest.get((pos["X"], pos["Y"]), 0.0), f"rapid into uncut material: {line}"
        else:
            assert start["X"] is not None and start["Z"] is not None and feed, f"cut from an unknown position: {line}"
            if code in (2, 3):
                cx, cy = start["X"] + float(letters.get("I", 0)), start["Y"] + float(letters.get("J", 0))
                r0 = math.hypot(start["X"] - cx, start["Y"] - cy)
                assert abs(r0 - math.hypot(pos["X"] - cx, pos["Y"] - cy)) < 0.002, f"arc radius mismatch: {line}"
                length = math.tau * r0 if (start["X"], start["Y"]) == (pos["X"], pos["Y"]) else math.pi * r0
            else:
                length = math.dist((start["X"], start["Y"]), (pos["X"], pos["Y"]))
            drop = start["Z"] - pos["Z"]
            if drop > 1e-9:
                # 0.5 % for coordinates rounded to 4 decimals on very short ramps
                assert drop / math.hypot(length, drop) * feed <= plunge * 1.005, f"goes down faster than plunge: {line}"
            key = (pos["X"], pos["Y"])
            deepest[key] = min(deepest.get(key, 0.0), pos["Z"])
        moves.append((code, start, dict(pos)))
    return moves


def check_file(program, s, ops):
    """ops: the operations in the file, as in its name, e.g. "text+grid"."""
    settings = [gs._op_settings(s, op) for op in ops.split("+")]
    moves = simulate(program, s, max(o.plunge for o in settings))
    assert min(end["Z"] for _, _, end in moves) == pytest.approx(-max(o.depth for o in settings))
    xs = [end["X"] for _, _, end in moves if end["X"] is not None]
    ys = [end["Y"] for _, _, end in moves if end["Y"] is not None]
    origin = {"bottom-left": (0, 0), "bottom-right": (s.sheet_width, 0), "top-left": (0, s.sheet_height),
              "top-right": (s.sheet_width, s.sheet_height), "center": (s.sheet_width / 2, s.sheet_height / 2)}
    ox, oy = origin[s.gcode_origin]
    assert -ox - 1e-6 <= min(xs) and max(xs) <= s.sheet_width - ox + 1e-6
    assert -oy - 1e-6 <= min(ys) and max(ys) <= s.sheet_height - oy + 1e-6
    return moves


def test_one_file_per_tool_in_order():
    job = make_job()
    files = gcode_files(job)
    assert list(files) == ["t_sheet01_1_staples_T1.ngc", "t_sheet01_2_text+grid_T2.ngc"]  # text and grid share the V-bit
    for name, program in files.items():
        check_file(program, job.settings, name.split("_")[3])


@pytest.mark.parametrize("origin", ["top-left", "top-right", "bottom-left", "bottom-right", "center"])
def test_origin(origin):
    job = make_job(gcode_origin=origin)
    for name, program in gcode_files(job).items():
        check_file(program, job.settings, name.split("_")[3])


def test_tools_decide_the_files():
    files = gcode_files(make_job())
    assert "(Text:" in files["t_sheet01_2_text+grid_T2.ngc"] and "(Grid lines:" in files["t_sheet01_2_text+grid_T2.ngc"]
    job = make_job(gcode_grid_tool=3)
    assert list(gcode_files(job)) == ["t_sheet01_1_staples_T1.ngc", "t_sheet01_2_text_T2.ngc", "t_sheet01_3_grid_T3.ngc"]
    for name, program in gcode_files(job).items():
        check_file(program, job.settings, name.split("_")[3])


def test_disabled_operations_are_left_out():
    assert list(gcode_files(make_job(gcode_text_enabled=False))) == ["t_sheet01_1_staples_T1.ngc", "t_sheet01_2_grid_T2.ngc"]
    off = {f"gcode_{op}_enabled": False for op, _, _ in gs.GCODE_OPS}
    assert gcode_files(make_job(**off)) == {}


@pytest.mark.parametrize("direction, arc", [("climb", "G3"), ("conventional", "G2")])
def test_holes_wider_than_the_tool_are_milled_out(direction, arc):
    job = make_job(gcode_staples_tool_diameter=1.0, gcode_direction=direction)
    program = gcode_files(job)["t_sheet01_1_staples_T1.ngc"]
    moves = check_file(program, job.settings, "staples")
    assert arc in program and ({"G2", "G3"} - {arc}).isdisjoint(re.findall(r"^G[23](?= )", program, re.M))
    # A 5 mm hole with a 1 mm tool needs several rings to clear the middle: the cuts reach the centre.
    cuts = [(end["X"], end["Y"]) for code, _, end in moves if code and end["Z"] < 0]
    assert any(math.dist(p, (10, -50)) < 0.5 for p in cuts)


def test_tool_as_wide_as_the_holes_plunges():
    job = make_job(gcode_staples_tool_diameter=3.5, edge_hole_diameter=3.5, edge_slot_length=0, cell_slot_length=0)
    program = gcode_files(job)["t_sheet01_1_staples_T1.ngc"]
    check_file(program, job.settings, "staples")
    assert not re.search(r"^G[23] ", program, re.M)
    assert not any("staple tool" in w for w in job.warnings)


def test_tool_wider_than_holes_warns():
    assert any("staple tool" in w for w in make_job(gcode_staples_tool_diameter=4.0).warnings)


def test_ramp_and_plunge_entries():
    ramped = gcode_files(make_job(gcode_text_enabled=False))["t_sheet01_2_grid_T2.ngc"]
    assert re.search(r"^G1 X[\d.]+ Z-0.35", ramped, re.M)  # down half way along the line, then back
    straight = gcode_files(make_job(gcode_text_enabled=False, gcode_ramp_angle=0))["t_sheet01_2_grid_T2.ngc"]
    assert not re.search(r"^G1 (?=.*[XY])(?=.*Z)", straight, re.M)


def test_passes_park_and_spindle():
    job = make_job(gcode_text_step=0.1, gcode_text_rpm=0, gcode_grid_enabled=False, gcode_park_x=0, gcode_park_y=0)
    files = gcode_files(job)
    text = files["t_sheet01_2_text_T2.ngc"]
    check_file(text, job.settings, "text")
    assert "Z-0.1 " in text or "Z-0.1\n" in text
    assert not re.search(r"^M[35]\b", text, re.M)
    assert text.splitlines()[-2] == "G0 X0 Y0"
    assert "M3 S16000" in files["t_sheet01_1_staples_T1.ngc"] and "M5" in files["t_sheet01_1_staples_T1.ngc"]


def test_web_download():
    client = webapp.app.test_client()
    settings = gs.load_presets(gs.DEFAULT_PRESETS_FILE)[PRESET]
    body = {"settings": settings, "codes": "PL37..PL40", "format": "gcode"}
    response = client.post("/api/download", json=body)
    assert response.status_code == 200
    assert zipfile.ZipFile(io.BytesIO(response.data)).namelist() == [
        "PL37-PL40_sheet01_1_staples_T1.ngc", "PL37-PL40_sheet01_2_text+grid_T2.ngc"]

    only_grid = {**settings, "gcode_staples_enabled": False, "gcode_text_enabled": False}
    response = client.post("/api/download", json={**body, "settings": only_grid})
    assert response.mimetype == "text/plain" and response.data.startswith(b"(PL37-PL40")

    none = {**only_grid, "gcode_grid_enabled": False}
    assert client.post("/api/download", json={**body, "settings": none}).status_code == 400

    zipped = client.post("/api/download", json={**body, "format": "zip"})
    assert any(name.endswith(".ngc") for name in zipfile.ZipFile(io.BytesIO(zipped.data)).namelist())


def text_plates(order):
    """The plates the text cuts visit, in order, as (row, column) with row 1 at the bottom."""
    job = make_job(gcode_text_order=order, gcode_grid_enabled=False, gcode_origin="bottom-left")
    program = gcode_files(job)["t_sheet01_2_text_T2.ngc"]
    g = job.grid
    visits = []
    for code, start, end in check_file(program, job.settings, "text"):
        if code and end["Z"] < 0:
            plate = (int((end["Y"] - g.y0) // g.plate_h) + 1, int((end["X"] - g.x0) // g.plate_w) + 1)
            if not visits or visits[-1] != plate:
                visits.append(plate)
    return job, visits


def test_text_plate_by_plate_from_the_bottom():
    job, visits = text_plates("plate by plate")
    plates_with_text = {(p.row, p.col) for p in job.sheets[0].plates if p.code}
    assert len(visits) == len(plates_with_text) and set(visits) == plates_with_text  # each plate once, finished
    assert [row for row, _ in visits] == sorted(row for row, _ in visits)  # bottom row first, then up
    first_row = [col for row, col in visits if row == 1]
    second_row = [col for row, col in visits if row == 2]
    assert first_row == sorted(first_row) and second_row == sorted(second_row, reverse=True)  # back and forth


def test_text_row_by_row_from_the_bottom():
    _, visits = text_plates("row by row")
    rows = [row for row, _ in visits]
    assert rows == sorted(rows)  # never back to a lower row


def test_text_free_order_is_the_shortest_way():
    _, visits = text_plates("free")
    rows = [row for row, _ in visits]
    assert rows != sorted(rows)


def test_selected_plates_only():
    job = make_job(gcode_origin="bottom-left")
    picked = {(1, 1), (1, 2), (3, 5)}
    files = gs.sheet_gcode(job, job.sheets[0], "t", "test", picked)
    assert list(files) == ["t_sheet01_2_text+grid_T2_selected.ngc"]  # no staple holes; numbered as in the full export
    program = files["t_sheet01_2_text+grid_T2_selected.ngc"].decode()
    codes = {(p.row, p.col): p.code for p in job.sheets[0].plates}
    assert f"(Plates: {codes[1, 1]} [1:1], {codes[1, 2]} [1:2], {codes[3, 5]} [3:5])" in program
    rects = [job.grid.plate_rect(row, col) for row, col in picked]
    cuts = [(end["X"], end["Y"]) for code, _, end in check_file(program, job.settings, "text+grid") if code and end["Z"] < 0]
    assert all(any(x0 - 1e-6 <= x <= x0 + w + 1e-6 and y0 - 1e-6 <= y <= y0 + h + 1e-6 for x0, y0, w, h in rects)
               for x, y in cuts)  # nothing outside the picked plates
    for x0, y0, w, h in rects:  # and the text of each of them
        assert any(x0 + 1 < x < x0 + w - 1 and y0 + 1 < y < y0 + h - 1 for x, y in cuts)


def test_plate_edges_are_cut_once():
    grid = make_job().grid
    edges = gs.plate_edges(grid, {(1, 1), (1, 2)})  # two plates side by side
    assert len(edges) == 5  # bottom and top joined across both, three uprights


def test_selected_needs_plates_and_keeps_numbering():
    job = make_job(gcode_staples_tool=2)  # staples, text and grid all in one file
    assert list(gs.sheet_gcode(job, job.sheets[0], "t", "test", {(1, 1)})) == ["t_sheet01_1_text+grid_T2_selected.ngc"]
    with pytest.raises(ValueError, match="Select at least one plate"):
        gs.sheet_gcode(job, job.sheets[0], "t", "test", set())


def test_web_selected_download():
    client = webapp.app.test_client()
    settings = gs.load_presets(gs.DEFAULT_PRESETS_FILE)[PRESET]
    body = {"settings": settings, "codes": "PL37..PL40", "format": "gcode", "plates": [[1, 1], [1, 2]]}
    response = client.post("/api/download", json=body)
    assert response.headers["Content-Disposition"] == 'attachment; filename="PL37-PL40_sheet01_2_text+grid_T2_selected.ngc"'
    assert client.post("/api/download", json={**body, "plates": "nonsense"}).status_code == 400
    assert client.post("/api/download", json={**body, "plates": []}).status_code == 400
    full = client.post("/api/download", json={**body, "plates": None})
    assert full.data[:2] == b"PK"  # without plates: the whole sheet, staple holes too


@pytest.mark.parametrize("style, line", [("G4 P seconds", "G4 P2.5"), ("G4 P milliseconds", "G4 P2500"),
                                         ("G4 X seconds", "G4 X2.5")])
def test_spindle_wait_in_the_controllers_units(style, line):
    for program in gcode_files(make_job(gcode_spinup=2.5, gcode_dwell=style)).values():
        lines = program.splitlines()
        assert lines[lines.index(next(l for l in lines if l.startswith("M3 "))) + 1] == line


def pauses(order, **overrides):
    """The text file with a pause every 5 plates, and the lines of each pause from lifting to the restart."""
    job = make_job(gcode_text_order=order, gcode_grid_enabled=False, gcode_pause_every=5, **overrides)
    program = gcode_files(job)["t_sheet01_2_text_T2.ngc"]
    check_file(program, job.settings, "text")
    lines = program.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("(Pause:")]
    return job, program, [lines[i - 1:lines.index("M3 S18000", i) + 2] for i in starts]


def test_pause_every_few_plates():
    job, program, found = pauses("plate by plate", gcode_pause_seconds=45, gcode_dwell="G4 P milliseconds")
    plates = sum(1 for p in job.sheets[0].plates if p.code)
    assert len(found) == (plates - 1) // 5  # never after the last plate
    assert all(p == ["G0 Z20", "(Pause: 5 plates since the last pause)", "M5", "G4 P45000", "M3 S18000",
                     "G4 P3000"] for p in found)
    assert "M0" not in program.splitlines()


def test_pause_at_row_ends_and_with_m0():
    job, program, found = pauses("row by row", gcode_pause_stop=True, gcode_pause_z=2)
    rows = {p.row for p in job.sheets[0].plates if p.code}
    assert len(found) == len(rows) - 1  # each row has more than 5 plates: a pause after every row but the last
    # a pause height below the safe height lifts to the safe height
    assert all(p[0] == f"G0 Z{gs._num(job.settings.gcode_safe_z)}" and "M0" in p for p in found)


def test_pause_in_free_order():
    job, program, found = pauses("free")
    plates = sum(1 for p in job.sheets[0].plates if p.code)
    assert len(found) == (plates - 1) // 5


def test_no_pauses_by_default():
    assert "(Pause:" not in gcode_files(make_job())["t_sheet01_2_text+grid_T2.ngc"]


@pytest.mark.parametrize("angle", [0, 90, 30])
def test_letter_cells_hold_their_strokes(angle):
    """The preview picks letters by these cells, so each stroke must lie in the cell of its letter."""
    job = make_job("PL37", text_angle=angle)
    shape = job.shapes["PL37"]
    assert len(shape.cells) == 4 and set(shape.letters) == {1, 2, 3, 4}
    for stroke, i in zip(shape.strokes, shape.letters):
        for x, _ in gs.rotate(stroke, -angle):
            assert shape.cells[i - 1][0] - 0.01 <= x <= shape.cells[i - 1][1] + 0.01


def test_selected_letters_only():
    job = make_job("PL37..PL40", gcode_origin="bottom-left")
    files = gs.sheet_gcode(job, job.sheets[0], "t", "test", set(), {(1, 1, 2, 2), (1, 1, 2, 4)})
    assert list(files) == ["t_sheet01_2_text_T2_selected.ngc"]  # no outline
    program = files["t_sheet01_2_text_T2_selected.ngc"].decode()
    assert "(test: selected 2 letters: text)" in program and "(Plates: PL37 [1:1] copy 2 = _L_7)" in program
    cuts = [(end["X"], end["Y"]) for code, _, end in check_file(program, job.settings, "text") if code and end["Z"] < 0]
    cx, cy = gs.text_centres(job.grid.plate_rect(1, 1), job.shapes["PL37"].height, job.settings)[1]
    cells = [job.shapes["PL37"].cells[i] for i in (1, 3)]
    half = job.settings.text_height / 2 + 0.01
    assert all(abs(y - cy) <= half and any(a <= x - cx <= b for a, b in cells) for x, y in cuts)
    assert all(any(a <= x - cx <= b for x, _ in cuts) for a, b in cells)  # both letters are there


def test_selected_letters_next_to_whole_plates():
    job = make_job("PL37..PL40")
    both = gs.sheet_gcode(job, job.sheets[0], "t", "test", {(1, 1)}, {(1, 1, 1, 1), (1, 2, 1, 1)})
    program = both["t_sheet01_2_text+grid_T2_selected.ngc"].decode()
    assert "selected 1 plate and 1 letter:" in program  # a letter of a whole plate adds nothing
    assert "(Plates: PL37 [1:1], PL38 [1:2] copy 1 = P___)" in program
    check_file(program, job.settings, "text+grid")
    with pytest.raises(ValueError, match="plate or letter"):
        gs.sheet_gcode(job, job.sheets[0], "t", "test", {(1, 1)} - {(1, 1)}, set())


def test_web_selected_letters():
    client = webapp.app.test_client()
    settings = gs.load_presets(gs.DEFAULT_PRESETS_FILE)[PRESET]
    body = {"settings": settings, "codes": "PL37..PL40", "format": "gcode", "plates": [], "letters": [[1, 1, 1, 2]]}
    response = client.post("/api/download", json=body)
    assert response.status_code == 200 and b"copy 1 = _L__" in response.data
    assert client.post("/api/download", json={**body, "letters": [[1, 1]]}).status_code == 400
    letters = client.post("/api/generate", json=body).get_json()["letters"]
    assert len(letters["codes"]["PL37"]["cells"]) == 4 and len(letters["codes"]["PL37"]["centres"]) == 4


def names(pattern, codes="PL37..PM02", preset="sildemåke", **overrides):
    job = make_job(codes, filename_gcode=pattern, **overrides)
    job.preset = preset
    return [n for sheet in job.sheets for n in gs.sheet_gcode(job, sheet, "run", "test")]


def test_filename_pattern():
    default = gs.default_settings()["filename_gcode"]
    assert names(default) == ["sildemake_run_sheet01_1_staples_T1.ngc", "sildemake_run_sheet01_2_text+grid_T2.ngc"]
    assert names(default, preset="")[0] == "run_sheet01_1_staples_T1.ngc"  # empty: its separator goes too
    assert names("{preset}-{ops} {depth}mm F{feed} S{rpm} P{plunge} {plate}", preset="a/b")[1] == (
        "a_b-text+grid_0.2+0.7mm_F1000_S18000_P300_40x115.ngc")
    assert names("{tool_name}_{first}_{last}_{codes}of{copies}")[0] == "4_mm_2_flute_end_mill_PL37_PM02_66of4.ngc"
    assert names("") == names(default)


def test_filenames_never_collide():
    assert names("{name}") == ["run_1.ngc", "run_2.ngc"]  # two tools
    two = names("{ops}", "A100..A199", gcode_staples_enabled=False)
    assert two == ["text+grid_sheet01.ngc", "text+grid_sheet02.ngc"]
    job = make_job(filename_gcode="{name}_{ops}")
    assert list(gs.sheet_gcode(job, job.sheets[0], "run", "t", {(1, 1)})) == ["run_text+grid_selected.ngc"]


@pytest.mark.parametrize("key, pattern, message", [
    ("filename_gcode", "{speed}", "no variable {speed}"), ("filename_gcode", "{name", "other half"),
    ("filename_drawing", "{rpm}", "no variable {rpm}")])
def test_bad_filename_patterns(key, pattern, message):
    with pytest.raises(ValueError, match=message.replace("{", "\\{")):
        gs.normalize_settings({key: pattern})


def test_filename_too_long():
    with pytest.raises(ValueError, match="characters long"):
        names("x" * 200)


def test_web_filenames_match_the_preview():
    client = webapp.app.test_client()
    settings = gs.load_presets(gs.DEFAULT_PRESETS_FILE)["sildemåke"]
    body = {"settings": {**settings, "gcode_grid_enabled": False, "filename_gcode": "{preset}_{name}_{depth}mm"},
            "codes": "AA1..AA5", "preset": "sildemåke", "format": "gcode"}
    sheet = client.post("/api/generate", json=body).get_json()["sheets"][0]
    assert sheet["files"] == {"filename_gcode": ["sildemake_AA1-AA5_0.45mm.ngc"],
                              "filename_drawing": ["sildemake_AA1-AA5_sheet01.svg"]}
    for fmt, expected in (("gcode", "sildemake_AA1-AA5_0.45mm.ngc"), ("svg", "sildemake_AA1-AA5_sheet01.svg"),
                          ("zip", "sildemake_AA1-AA5.zip")):
        response = client.post("/api/download", json={**body, "format": fmt})
        assert response.headers["Content-Disposition"] == f'attachment; filename="{expected}"'
