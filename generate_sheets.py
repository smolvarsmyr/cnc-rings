#!/usr/bin/env python3
"""Generate CNC engraving sheets for colour-ring plates.

Every code gets its own plate (a strip that is later cut out and rolled into
a ring) on which the code is engraved several times. The plates are laid out
in a grid on the sheet and separated by straight lines. Some plates can be
left empty to make room for staples that hold the sheet down, and staple
holes are also placed in the margin around the sheet.

One SVG and/or DXF file is written per sheet, with a separate layer for each
kind of toolpath so CAM software (VCarve, FreeCAD, ...) can pick them up:

    SHEET    outline of the sheet (reference only)
    GRID     straight lines separating the plates
    STAPLES  staple holes (sheet margin and skipped plates)
    TEXT     single-line engraving of the codes

Units are millimetres with the origin in the bottom-left corner of the sheet
(X right, Y up). Rows are numbered from the bottom and columns from the left,
both starting at 1.
"""

from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import math
import os
import re
import string
import sys
import tempfile
import textwrap
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.sax.saxutils import escape

from stroke_font import Point, Polyline, StrokeFont, load_font, rotate

HERE = Path(__file__).resolve().parent
FONTS_DIR = HERE / "fonts"
# User data (saved presets) lives in CNC_RINGS_DATA, or next to the code when that is not set.
# presets.default.json ships with the code and is used until presets are first saved.
DATA_DIR = Path(os.environ.get("CNC_RINGS_DATA") or HERE)
PRESETS_FILE = DATA_DIR / "presets.json"
DEFAULT_PRESETS_FILE = HERE / "presets.default.json"
EPS = 1e-6
MAX_RANGE = 100_000

# Layer name -> (DXF colour index, SVG stroke colour), in drawing order.
LAYERS = {
    "SHEET": (8, "#808080"),
    "GRID": (5, "#0057b8"),
    "STAPLES": (3, "#1a9e3a"),
    "TEXT": (1, "#d00000"),
}


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Field:
    key: str
    default: Any
    kind: str  # mm | number | int | bool | choice | font | text | auto_mm | cells | colour | filename
    group: str
    label: str
    help: str = ""
    choices: tuple[str, ...] = ()
    minimum: float | None = None


def _gcode_fields(op: str, group: str, tool: int, name: str, rpm: int, feed: float, plunge: float, depth: float,
                  step: float, diameter: float | None = None) -> list[Field]:
    """Settings for one G-code operation, all named gcode_<op>_..."""
    p = f"gcode_{op}_"
    fields = [
        Field(p + "enabled", True, "bool", group, "Export", "Write G-code for this operation."),
        Field(p + "tool", tool, "int", group, "Tool number",
              "Operations with the same tool number share a file, so tools are only changed between files.",
              minimum=0),
        Field(p + "tool_name", name, "text", group, "Tool", "Written into the file as a reminder of what to fit."),
    ]
    if diameter is not None:
        fields.append(Field(p + "tool_diameter", diameter, "mm", group, "Tool diameter",
                            "Holes wider than the tool are milled out from the middle; otherwise the tool plunges "
                            "straight in.", minimum=0.1))
    return fields + [
        Field(p + "rpm", rpm, "int", group, "Spindle speed (rpm)",
              "0 = no spindle commands, e.g. for a router switched on by hand.", minimum=0),
        Field(p + "feed", feed, "number", group, "Feed rate (mm/min)", minimum=1),
        Field(p + "plunge", plunge, "number", group, "Plunge rate (mm/min)", minimum=1),
        Field(p + "depth", depth, "mm", group, "Cut depth", "Below the top of the material.", minimum=0.01),
        Field(p + "step", step, "mm", group, "Depth per pass", "0 = the full depth in one pass.", minimum=0),
    ]


# What can be used as {variable} in the file name patterns, with an explanation for the page.
FILENAME_VARIABLES = {
    "preset": "name of the preset",
    "name": "File name under Codes, or the first and last code",
    "first": "first code on the sheet",
    "last": "last code on the sheet",
    "codes": "number of codes on the sheet",
    "sheet": "sheet number (01)",
    "sheets": "number of sheets",
    "plate": "plate size in mm (40x115)",
    "copies": "copies per plate",
    "date": "today (2026-01-31)",
    "time": "time of the export (1430)",
}
GCODE_FILENAME_VARIABLES = {
    "number": "number of the file in the order to run them",
    "ops": "what it cuts (staples, text, grid)",
    "tool": "tool number",
    "tool_name": "tool name",
    "rpm": "spindle speed",
    "feed": "feed rate, mm/min",
    "plunge": "plunge rate, mm/min",
    "depth": "cut depth, mm",
    "step": "depth per pass, mm (0 = one pass)",
    "selected": "the word selected, for files made with Select plates",
}

FIELDS = (
    Field("sheet_width", 600.0, "mm", "Sheet", "Sheet width", minimum=1),
    Field("sheet_height", 600.0, "mm", "Sheet", "Sheet height", minimum=1),
    Field("margin", 12.0, "mm", "Sheet", "Minimum margin",
          "Kept free along every edge without a margin of its own below.", minimum=0),
    Field("margin_left", None, "auto_mm", "Sheet", "Left margin",
          "Empty = automatic: at least the minimum margin. Fill in one side to put the plates exactly that far from "
          "that edge, e.g. to use the rest of a partly used sheet. With both or neither of two opposite sides filled "
          "in, the plates are centred between them.", minimum=0),
    Field("margin_right", None, "auto_mm", "Sheet", "Right margin", minimum=0),
    Field("margin_top", None, "auto_mm", "Sheet", "Top margin", minimum=0),
    Field("margin_bottom", None, "auto_mm", "Sheet", "Bottom margin", minimum=0),
    Field("sheet_outline", True, "bool", "Sheet", "Draw sheet outline", "Reference rectangle on the SHEET layer."),
    Field("sheet_colour", "#151515", "colour", "Sheet", "Sheet colour",
          "Colour of the material, for the preview only. The files keep their layer colours."),

    Field("plate_width", 40.0, "mm", "Plates", "Plate width", minimum=1),
    Field("plate_height", 115.0, "mm", "Plates", "Plate height", minimum=1),
    Field("columns", 0, "int", "Plates", "Columns", "0 = as many as fit.", minimum=0),
    Field("rows", 0, "int", "Plates", "Rows", "0 = as many as fit.", minimum=0),
    Field("fill_from", "bottom", "choice", "Plates", "Start filling from",
          "Codes fill each row left to right, starting with the bottom or the top row.", ("bottom", "top")),

    Field("font", "hershey_sans.json", "font", "Text", "Font"),
    Field("text_colour", "#f2f2f2", "colour", "Text", "Text colour",
          "Colour of the engraved text (or the paint in it), for the preview only."),
    Field("copies", 4, "int", "Text", "Copies per plate", minimum=1),
    Field("text_height", 15.5, "mm", "Text", "Text height", "Height of the capital letters.", minimum=0.1),
    Field("line_pitch", 21.5, "mm", "Text", "Distance between text rows",
          "Centre to centre (baseline to baseline).", minimum=0),
    Field("padding_top", 5.5, "mm", "Text", "Top padding",
          "From the top edge of the plate to the top of the first row.", minimum=0),
    Field("padding_side", 3.0, "mm", "Text", "Side padding",
          "Minimum free space left and right of the text (warns when a code is wider).", minimum=0),
    Field("text_valign", "top", "choice", "Text", "Vertical position",
          "Top uses the top padding; centre puts the text block in the middle of the plate.", ("top", "center")),
    Field("width_scale", 0.6, "number", "Text", "Width scale", "Horizontal stretch of the font; below 1 condenses.",
          minimum=0.05),
    Field("letter_spacing", 0.0, "mm", "Text", "Extra letter spacing"),
    Field("text_angle", 0.0, "number", "Text", "Text rotation (°)",
          "Counter-clockwise. 90 runs the code along the length of the plate."),

    Field("range_skip_letters", "", "text", "Codes", "Letters left out of ranges",
          "For example IOQ: ranges like AB..AZ then never produce codes containing these letters."),

    Field("skip_cells", [], "cells", "Skipped plates", "Skipped plates",
          "row:column pairs, e.g. 2:5, 2:10. Rows count from the bottom, columns from the left."),

    Field("edge_staples_x", 4, "int", "Edge staples", "Staples along bottom and top", minimum=0),
    Field("edge_staples_y", 4, "int", "Edge staples", "Staples along left and right", minimum=0),
    Field("edge_corner_offset", 55.0, "mm", "Edge staples", "Distance from corner",
          "From the sheet corner to the centre of the first and last staple on each edge.", minimum=0),
    Field("edge_inset", None, "auto_mm", "Edge staples", "Distance from edge",
          "From the sheet edge to the hole centres. Empty = centred in the margin.", minimum=0),
    Field("edge_leg_spacing", 10.0, "mm", "Edge staples", "Leg spacing",
          "Centre distance between the two holes of one staple. 0 = a single hole.", minimum=0),
    Field("edge_hole_diameter", 5.0, "mm", "Edge staples", "Hole diameter / slot width", minimum=0.1),
    Field("edge_slot_length", 0.0, "mm", "Edge staples", "Slot length",
          "Overall length of slotted holes, across the staple. 0 = round holes.", minimum=0),

    Field("cell_staples", 1, "int", "Staples in skipped plates", "Staples per plate", minimum=0),
    Field("cell_staple_pitch", 30.0, "mm", "Staples in skipped plates", "Distance between staples",
          "Used when there is more than one staple per plate; they are stacked vertically.", minimum=0),
    Field("cell_leg_axis", "vertical", "choice", "Staples in skipped plates", "Leg direction",
          choices=("vertical", "horizontal")),
    Field("cell_leg_spacing", 10.0, "mm", "Staples in skipped plates", "Leg spacing", minimum=0),
    Field("cell_hole_diameter", 3.5, "mm", "Staples in skipped plates", "Hole diameter / slot width", minimum=0.1),
    Field("cell_slot_length", 8.5, "mm", "Staples in skipped plates", "Slot length",
          "Overall length of slotted holes, across the staple. 0 = round holes.", minimum=0),

    Field("dxf_version", "R2000", "choice", "Output", "DXF version",
          "R2000 works in VCarve and FreeCAD; R12 for very old software.", ("R12", "R2000", "R2010", "R2018")),

    Field("filename_gcode", "{preset}_{name}_sheet{sheet}_{number}_{ops}_T{tool}_{selected}", "filename", "File names",
          "G-code files", "Text with {variables}, without the extension. A variable that is empty is left out "
          "together with the separator before it. When a file cuts several things with different values, they are "
          "joined: 0.2+0.7.", (*FILENAME_VARIABLES, *GCODE_FILENAME_VARIABLES)),
    Field("filename_drawing", "{preset}_{name}_sheet{sheet}", "filename", "File names", "SVG, DXF and DWG files", "",
          tuple(FILENAME_VARIABLES)),

    Field("gcode_safe_z", 5.0, "mm", "G-code", "Safe height",
          "For all moves between cuts. Z0 is the top of the material.", minimum=0.5),
    Field("gcode_plunge_z", 1.0, "mm", "G-code", "Rapid down to",
          "Height above the material where the tool slows down to the plunge rate.", minimum=0),
    Field("gcode_origin", "top-left", "choice", "G-code", "X0 Y0 is at",
          "The point of the sheet the machine is zeroed on, shown as a green square in the preview.",
          ("top-left", "top-right", "bottom-left", "bottom-right", "center")),
    Field("gcode_ramp_angle", 22.5, "number", "G-code", "Ramp angle (°)",
          "Lines and slots are entered by ramping down along the first bit of the path and back. "
          "0 = plunge straight down.", minimum=0),
    Field("gcode_direction", "climb", "choice", "G-code", "Milling direction",
          "For staple holes wider than the tool, with the spindle turning clockwise (M3).",
          ("climb", "conventional")),
    Field("gcode_spinup", 3.0, "number", "G-code", "Spindle spin-up wait (s)", minimum=0),
    Field("gcode_dwell", "G4 P seconds", "choice", "G-code", "Wait command",
          "How the controller reads G4. GRBL, LinuxCNC and UCCNC take P in seconds. Fanuc-style controllers "
          "such as DDCS take P in milliseconds, or X in seconds; there G4 P3 waits only 3 ms.",
          ("G4 P seconds", "G4 P milliseconds", "G4 X seconds")),
    Field("gcode_park_x", None, "auto_mm", "G-code", "Park at X",
          "Where the tool goes when a file ends, in G-code coordinates. Empty = stay above the last cut."),
    Field("gcode_park_y", None, "auto_mm", "G-code", "Park at Y"),
    Field("gcode_extension", "ngc", "choice", "G-code", "File extension", choices=("ngc", "nc", "gcode", "tap", "cnc")),

    # Defaults for cast acrylic: a 4 mm end mill for the staple holes, and one V-bit for the text and the grid,
    # so those two share a file. Depths are from the MillMage setup for 2.5 mm sheets.
    *_gcode_fields("staples", "G-code: staple holes", 1, "4 mm 2 flute end mill", 16000, feed=1500.0, plunge=300.0,
                   depth=2.5, step=1.0, diameter=4.0),
    *_gcode_fields("text", "G-code: text", 2, "60° V-bit, 0.7 mm tip", 18000, feed=1000.0, plunge=300.0, depth=0.2,
                   step=0.0),
    Field("gcode_text_order", "plate by plate", "choice", "G-code: text", "Order",
          "Plate by plate finishes one plate (ring) before the next; row by row one row of plates. Both start at the "
          "bottom row and work up, going back and forth along the rows. Free takes the shortest way over the "
          "whole sheet.", ("plate by plate", "row by row", "free")),
    Field("gcode_pause_every", 0, "int", "G-code: text", "Pause after every … plates",
          "0 = no pauses. Lifts the tool, stops the spindle and waits, so the bit and the spindle can cool and you "
          "can clean the bit. With row by row the pause comes at the end of a row, with free order after the "
          "codes of that many plates.", minimum=0),
    Field("gcode_pause_seconds", 30.0, "number", "G-code: text", "Pause length (s)",
          "How long the spindle stays off. It then starts again, with the spin-up wait.", minimum=0),
    Field("gcode_pause_z", 20.0, "mm", "G-code: text", "Lift to during a pause",
          "Height above the material; at least the safe height.", minimum=0),
    Field("gcode_pause_stop", False, "bool", "G-code: text", "Wait for Start after a pause",
          "Adds M0 after the wait: the machine stops until you press Start, e.g. to clean the bit."),
    *_gcode_fields("grid", "G-code: grid lines", 2, "60° V-bit, 0.7 mm tip", 18000, feed=1000.0, plunge=300.0,
                   depth=0.7, step=0.0),
)
FIELD_BY_KEY = {f.key: f for f in FIELDS}


def default_settings() -> dict[str, Any]:
    return {f.key: copy.deepcopy(f.default) for f in FIELDS}


def normalize_settings(raw: dict[str, Any] | None = None) -> tuple[SimpleNamespace, list[str]]:
    """Merge ``raw`` onto the defaults and validate it. Raises ValueError on bad values."""
    values = default_settings()
    warnings = []
    for key, value in (raw or {}).items():
        f = FIELD_BY_KEY.get(key)
        if f is None:
            warnings.append(f"Unknown setting '{key}' ignored.")
            continue
        values[key] = _coerce(f, value)
    return SimpleNamespace(**values), warnings


def _coerce(f: Field, value: Any) -> Any:
    if f.kind == "bool":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if f.kind == "auto_mm" and (value is None or str(value).strip().lower() in ("", "auto", "none")):
        return None
    if f.kind in ("mm", "number", "int", "auto_mm"):
        try:
            num = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{f.label}: '{value}' is not a number") from None
        if not math.isfinite(num):
            raise ValueError(f"{f.label}: '{value}' is not a number")
        if f.kind == "int":
            if num != int(num):
                raise ValueError(f"{f.label}: must be a whole number")
            num = int(num)
        if f.minimum is not None and num < f.minimum:
            raise ValueError(f"{f.label}: must be at least {f.minimum:g}")
        return num
    if f.kind == "choice":
        match = {c.lower(): c for c in f.choices}.get(str(value).strip().lower())
        if match is None:
            raise ValueError(f"{f.label}: must be one of {', '.join(f.choices)}")
        return match
    if f.kind == "cells":
        return parse_cells(value)
    if f.kind == "filename":
        pattern = str(value or "").strip() or f.default
        for variable in re.findall(r"\{([^{}]*)\}", pattern):
            if variable not in f.choices:
                raise ValueError(f"{f.label}: there is no variable {{{variable}}} for these files; "
                                 f"use {', '.join(f.choices)}")
        if re.search(r"[{}]", re.sub(r"\{[^{}]*\}", "", pattern)):
            raise ValueError(f"{f.label}: a {{ or }} is missing its other half")
        return pattern
    if f.kind == "colour":
        colour = str(value).strip().lower()
        if re.fullmatch(r"#[0-9a-f]{3}", colour):
            colour = "#" + "".join(c * 2 for c in colour[1:])
        if not re.fullmatch(r"#[0-9a-f]{6}", colour):
            raise ValueError(f"{f.label}: '{value}' is not a colour like #1a2b3c")
        return colour
    return str(value).strip()


def parse_cells(value: Any) -> list[list[int]]:
    """Parse skipped plates given as "2:5, 2:10" or [[2, 5], [2, 10]]."""
    if isinstance(value, str):
        pairs = []
        for token in re.split(r"[\s,;]+", value.strip()):
            if not token:
                continue
            m = re.fullmatch(r"(\d+):(\d+)", token)
            if not m:
                raise ValueError(f"Skipped plates: '{token}' is not row:column")
            pairs.append((int(m[1]), int(m[2])))
    else:
        try:
            pairs = [(int(r), int(c)) for r, c in value or []]
        except (TypeError, ValueError):
            raise ValueError("Skipped plates: expected a list of [row, column] pairs") from None
    if any(r < 1 or c < 1 for r, c in pairs):
        raise ValueError("Skipped plates: rows and columns start at 1")
    return [list(p) for p in sorted(set(pairs))]


def format_cells(cells: list[list[int]]) -> str:
    return ", ".join(f"{r}:{c}" for r, c in cells)


# --------------------------------------------------------------------------
# Codes
# --------------------------------------------------------------------------

def parse_codes(text: str, skip_letters: str = "") -> list[str]:
    """Split a list of codes and expand ranges.

    Codes are separated by new lines, commas, semicolons or spaces. A range is
    written FIRST..LAST (or FIRST-LAST when both ends have the same pattern of
    letters and digits) and counts like an odometer: PL98..PM01 gives PL98,
    PL99, PM00, PM01.
    """
    codes: list[str] = []
    for token in re.split(r"[\s,;]+", text.strip()):
        if not token:
            continue
        if ".." in token:
            first, _, last = token.partition("..")
            codes.extend(expand_range(first, last, skip_letters))
        elif token.count("-") == 1 and _same_pattern(*token.split("-")):
            codes.extend(expand_range(*token.split("-"), skip_letters))
        else:
            codes.append(token)
    return codes


def _same_pattern(a: str, b: str) -> bool:
    return (len(a) == len(b) >= 2
            and all(x.isdigit() == y.isdigit() and x.isalpha() == y.isalpha() for x, y in zip(a, b)))


def expand_range(first: str, last: str, skip_letters: str = "") -> list[str]:
    label = f"Range {first}..{last}"
    if not first or len(first) != len(last):
        raise ValueError(f"{label}: both ends must have the same number of characters")
    skip = set(skip_letters.upper())
    prefix = next((i for i, (a, b) in enumerate(zip(first, last)) if a != b), len(first))

    alphabets = []
    for i, (a, b) in enumerate(zip(first, last)):
        if i < prefix:
            alphabets.append(a)  # common prefix never changes
        elif a.isdigit() and b.isdigit():
            alphabets.append(string.digits)
        elif a.isalpha() and b.isalpha() and a.isupper() == b.isupper():
            letters = string.ascii_uppercase if a.isupper() else string.ascii_lowercase
            alphabets.append("".join(ch for ch in letters if ch.upper() not in skip))
        else:
            raise ValueError(f"{label}: '{a}' and '{b}' are not both digits or both letters of the same case")

    def indices(code: str) -> list[int]:
        out = []
        for ch, alphabet in zip(code, alphabets):
            if ch not in alphabet:
                raise ValueError(f"{label}: '{ch}' is one of the letters left out of ranges")
            out.append(alphabet.index(ch))
        return out

    pos, end = indices(first), indices(last)
    if end < pos:
        raise ValueError(f"{label}: the last code comes before the first")
    codes = []
    while True:
        codes.append("".join(alphabet[i] for alphabet, i in zip(alphabets, pos)))
        if pos == end:
            return codes
        if len(codes) >= MAX_RANGE:
            raise ValueError(f"{label}: more than {MAX_RANGE} codes")
        k = len(pos) - 1
        while True:  # odometer increment; cannot overflow because end > pos
            pos[k] += 1
            if pos[k] < len(alphabets[k]):
                break
            pos[k] = 0
            k -= 1


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------

@dataclass
class Polylines:
    lines: list[Polyline]
    closed: bool = False
    copy: int = 0  # for text: which copy on the plate, 1 = top
    letters: list[int] = field(default_factory=list)  # for text: which letter of the code each line is part of, from 1


@dataclass
class Circle:
    center: Point
    radius: float


@dataclass
class Slot:
    """Rounded slot: a stadium between the centres ``a`` and ``b`` of its end arcs."""
    a: Point
    b: Point
    radius: float


Shape = Polylines | Circle | Slot


@dataclass
class Grid:
    x0: float
    y0: float
    cols: int
    rows: int
    plate_w: float
    plate_h: float

    @property
    def width(self) -> float:
        return self.cols * self.plate_w

    @property
    def height(self) -> float:
        return self.rows * self.plate_h

    def plate_rect(self, row: int, col: int) -> tuple[float, float, float, float]:
        return (self.x0 + (col - 1) * self.plate_w, self.y0 + (row - 1) * self.plate_h, self.plate_w, self.plate_h)


Letter = tuple[int, int, int, int]  # plate row, plate column, copy on the plate (1 = top), letter of the code (from 1)


@dataclass
class Plate:
    row: int
    col: int
    rect: tuple[float, float, float, float]
    code: str | None = None
    skipped: bool = False


@dataclass
class Sheet:
    number: int
    plates: list[Plate]
    layers: dict[str, list[Shape]]


@dataclass
class Job:
    settings: SimpleNamespace
    codes: list[str]
    grid: Grid
    sheets: list[Sheet]
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    shapes: dict[str, CodeShape] = field(default_factory=dict)  # code -> its text
    preset: str = ""  # name of the preset the settings came from, for the file names


@dataclass
class CodeShape:
    strokes: list[Polyline]  # centred on (0, 0), already rotated
    width: float  # size of the rotated text box along X
    height: float  # and along Y
    cells: list[tuple[float, float]]  # from x to x of each letter, before rotating
    letters: list[int]  # the letter each stroke is part of, from 1


def available_space(s: SimpleNamespace) -> tuple[float, float]:
    """Width and height inside the margins."""
    def margin(side: str) -> float:
        own = getattr(s, f"margin_{side}")
        return s.margin if own is None else own
    return (s.sheet_width - margin("left") - margin("right"), s.sheet_height - margin("bottom") - margin("top"))


def _grid_start(size: float, used: float, near: float | None, far: float | None) -> float:
    """Where the grid starts along one axis: against the side whose margin is set, otherwise centred."""
    if near is not None and far is None:
        return near
    if far is not None and near is None:
        return size - far - used
    return ((near or 0.0) + size - (far or 0.0) - used) / 2


def compute_grid(s: SimpleNamespace) -> Grid:
    avail_w, avail_h = available_space(s)
    cols = s.columns or int((avail_w + EPS) // s.plate_width)
    rows = s.rows or int((avail_h + EPS) // s.plate_height)
    if cols < 1 or rows < 1:
        raise ValueError(f"No plates fit: {s.plate_width:g} x {s.plate_height:g} mm plates, "
                         f"but only {max(avail_w, 0):g} x {max(avail_h, 0):g} mm inside the margins")
    return Grid(_grid_start(s.sheet_width, cols * s.plate_width, s.margin_left, s.margin_right),
                _grid_start(s.sheet_height, rows * s.plate_height, s.margin_bottom, s.margin_top),
                cols, rows, s.plate_width, s.plate_height)


def shape_code(code: str, s: SimpleNamespace, font: StrokeFont) -> tuple[CodeShape, set[str]]:
    strokes, missing = font.render(code, s.text_height, s.width_scale, s.letter_spacing)
    xs = [x for stroke in strokes for x, _ in stroke]
    xmin, xmax = (min(xs), max(xs)) if xs else (0.0, 0.0)
    cx, cy = (xmin + xmax) / 2, s.text_height / 2
    strokes = [rotate([(x - cx, y - cy) for x, y in stroke], s.text_angle) for stroke in strokes]
    w, h = xmax - xmin, s.text_height
    a = math.radians(s.text_angle)
    cells = font.cells(code, s.text_height, s.width_scale, s.letter_spacing)
    return CodeShape(strokes, abs(w * math.cos(a)) + abs(h * math.sin(a)),
                     abs(w * math.sin(a)) + abs(h * math.cos(a)),
                     [(x0 - cx, x1 - cx) for x0, x1, _ in cells],
                     [i for i, (_, _, n) in enumerate(cells, 1) for _ in range(n)]), missing


def text_block_height(s: SimpleNamespace, row_height: float) -> float:
    return (s.copies - 1) * s.line_pitch + row_height


def text_centres(rect: tuple[float, float, float, float], row_height: float, s: SimpleNamespace) -> list[Point]:
    x, y, w, h = rect
    if s.text_valign == "top":
        first = y + h - s.padding_top - row_height / 2
    else:
        first = y + h / 2 + text_block_height(s, row_height) / 2 - row_height / 2
    return [(x + w / 2, first - i * s.line_pitch) for i in range(s.copies)]


def grid_lines(grid: Grid) -> list[Shape]:
    x1, y1 = grid.x0 + grid.width, grid.y0 + grid.height
    lines: list[Shape] = []
    for r in range(grid.rows + 1):
        y = grid.y0 + r * grid.plate_h
        lines.append(Polylines([[(grid.x0, y), (x1, y)]]))
    for c in range(grid.cols + 1):
        x = grid.x0 + c * grid.plate_w
        lines.append(Polylines([[(x, grid.y0), (x, y1)]]))
    return lines


def staple(center: Point, vertical: bool, spacing: float, hole_d: float, slot_len: float) -> list[Shape]:
    """Holes for one staple: two legs ``spacing`` apart along the leg axis."""
    cx, cy = center
    ux, uy = (0.0, 1.0) if vertical else (1.0, 0.0)  # leg axis
    px, py = uy, ux  # across the staple, the direction slots are stretched in
    half = spacing / 2
    legs = [(cx - ux * half, cy - uy * half), (cx + ux * half, cy + uy * half)] if spacing > 0 else [center]
    r = hole_d / 2
    stretch = max(0.0, (slot_len - hole_d) / 2)
    if stretch <= 0:
        return [Circle(leg, r) for leg in legs]
    return [Slot((lx - px * stretch, ly - py * stretch), (lx + px * stretch, ly + py * stretch), r) for lx, ly in legs]


def edge_staples(s: SimpleNamespace, grid: Grid) -> list[Shape]:
    W, H = s.sheet_width, s.sheet_height
    margin = {"bottom": grid.y0, "top": H - grid.y0 - grid.height,
              "left": grid.x0, "right": W - grid.x0 - grid.width}

    def inset(side: str) -> float:
        return s.edge_inset if s.edge_inset is not None else margin[side] / 2

    def spots(length: float, n: int) -> list[float]:
        if n <= 0:
            return []
        if n == 1:
            return [length / 2]
        a, b = s.edge_corner_offset, length - s.edge_corner_offset
        return [a + (b - a) * k / (n - 1) for k in range(n)]

    hole = (s.edge_leg_spacing, s.edge_hole_diameter, s.edge_slot_length)
    shapes: list[Shape] = []
    for x in spots(W, s.edge_staples_x):
        shapes += staple((x, inset("bottom")), False, *hole)
    for y in spots(H, s.edge_staples_y):
        shapes += staple((W - inset("right"), y), True, *hole)
    for x in reversed(spots(W, s.edge_staples_x)):
        shapes += staple((x, H - inset("top")), False, *hole)
    for y in reversed(spots(H, s.edge_staples_y)):
        shapes += staple((inset("left"), y), True, *hole)
    return shapes


def plate_staples(s: SimpleNamespace, grid: Grid, cells: list[tuple[int, int]]) -> list[Shape]:
    shapes: list[Shape] = []
    n = s.cell_staples
    for row, col in cells:
        x, y, w, h = grid.plate_rect(row, col)
        for k in range(n):
            cy = y + h / 2 + ((n - 1) / 2 - k) * s.cell_staple_pitch
            shapes += staple((x + w / 2, cy), s.cell_leg_axis == "vertical",
                             s.cell_leg_spacing, s.cell_hole_diameter, s.cell_slot_length)
    return shapes


def staples_of(other: SimpleNamespace, s: SimpleNamespace) -> list[Shape]:
    """The staple holes a sheet made with the settings ``other`` has, in the coordinates of a sheet made with
    ``s``. Sheets of different sizes are lined up at the G-code origin of ``s``, where both are zeroed."""
    grid = compute_grid(other)
    skipped = sorted((r, c) for r, c in {tuple(c) for c in other.skip_cells} if r <= grid.rows and c <= grid.cols)
    ox, oy = gcode_origin(s)
    px, py = gcode_origin(SimpleNamespace(**{**vars(other), "gcode_origin": s.gcode_origin}))
    dx, dy = ox - px, oy - py

    def moved(p: Point) -> Point:
        return p[0] + dx, p[1] + dy

    return [Circle(moved(h.center), h.radius) if isinstance(h, Circle) else Slot(moved(h.a), moved(h.b), h.radius)
            for h in edge_staples(other, grid) + plate_staples(other, grid, skipped)]


def plates_hit(sheet: Sheet, holes: list[Shape]) -> list[Plate]:
    """The plates that are not skipped and have one of these holes in them."""
    boxes = [shape_bbox(hole) for hole in holes]
    return [p for p in sheet.plates if not p.skipped
            and any(_overlaps(box, (p.rect[0], p.rect[1], p.rect[0] + p.rect[2], p.rect[1] + p.rect[3])) for box in boxes)]


def shape_bbox(shape: Shape) -> tuple[float, float, float, float]:
    if isinstance(shape, Circle):
        (x, y), r = shape.center, shape.radius
        return x - r, y - r, x + r, y + r
    if isinstance(shape, Slot):
        r = shape.radius
        return (min(shape.a[0], shape.b[0]) - r, min(shape.a[1], shape.b[1]) - r,
                max(shape.a[0], shape.b[0]) + r, max(shape.a[1], shape.b[1]) + r)
    xs = [x for line in shape.lines for x, _ in line]
    ys = [y for line in shape.lines for _, y in line]
    return min(xs), min(ys), max(xs), max(ys)


def _overlaps(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a[0] < b[2] - EPS and b[0] < a[2] - EPS and a[1] < b[3] - EPS and b[1] < a[3] - EPS


def _inside(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a[0] >= b[0] - EPS and a[1] >= b[1] - EPS and a[2] <= b[2] + EPS and a[3] <= b[3] + EPS


def _list(items: list[str], limit: int = 8) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def build_job(codes: list[str], s: SimpleNamespace, font: StrokeFont | None = None) -> Job:
    font = font or get_font(s.font)
    grid = compute_grid(s)
    warnings: list[str] = []

    avail_w, avail_h = available_space(s)
    if grid.width > avail_w + EPS or grid.height > avail_h + EPS:
        warnings.append(f"The plate grid ({grid.width:g} x {grid.height:g} mm) is larger than the space inside "
                        f"the margins ({max(avail_w, 0):g} x {max(avail_h, 0):g} mm). Set columns and rows to 0 "
                        "to use as many plates as fit.")

    skip_all = {tuple(c) for c in s.skip_cells}
    skipped = sorted(c for c in skip_all if c[0] <= grid.rows and c[1] <= grid.cols)
    if len(skipped) < len(skip_all):
        outside = [f"{r}:{c}" for r, c in sorted(skip_all - set(skipped))]
        warnings.append(f"Skipped plates outside the {grid.cols} x {grid.rows} grid are ignored: {_list(outside)}.")
    row_order = range(1, grid.rows + 1) if s.fill_from == "bottom" else range(grid.rows, 0, -1)
    free = [(r, c) for r in row_order for c in range(1, grid.cols + 1) if (r, c) not in skip_all]
    if not free:
        raise ValueError("Every plate on the sheet is skipped")

    dupes = sorted(code for code, n in Counter(codes).items() if n > 1)
    if dupes:
        warnings.append(f"Codes listed more than once: {_list(dupes)}.")

    # Text: shape every distinct code once and check that it fits its plate.
    shapes: dict[str, CodeShape] = {}
    missing: set[str] = set()
    for code in dict.fromkeys(codes):
        shapes[code], miss = shape_code(code, s, font)
        missing |= miss
    if missing:
        warnings.append(f"The font '{font.name}' has no glyph for: {' '.join(sorted(missing))}")

    room_w = s.plate_width - 2 * s.padding_side
    too_wide = [c for c, sh in shapes.items() if sh.width > room_w + EPS]
    if too_wide:
        widest = max(shapes[c].width for c in too_wide)
        warnings.append(f"Text wider than the plate allows ({room_w:g} mm between the side paddings, "
                        f"widest {widest:.1f} mm): {_list(too_wide)}.")
    row_h = max((sh.height for sh in shapes.values()), default=s.text_height)
    block = text_block_height(s, row_h)
    used = (s.padding_top + block) if s.text_valign == "top" else block
    if used > s.plate_height + EPS:
        warnings.append(f"The text block needs {used:.1f} mm but the plate is only {s.plate_height:g} mm high.")
    if s.copies > 1 and s.line_pitch < row_h - EPS:
        warnings.append(f"Text rows overlap: the distance between rows ({s.line_pitch:g} mm) is less than "
                        f"the height of a row ({row_h:.1f} mm).")

    # Staples and the drawing layers shared by every sheet.
    edge = edge_staples(s, grid)
    cell = plate_staples(s, grid, skipped)
    sheet_box = (0.0, 0.0, s.sheet_width, s.sheet_height)
    grid_box = (grid.x0, grid.y0, grid.x0 + grid.width, grid.y0 + grid.height)
    if any(_overlaps(shape_bbox(h), grid_box) for h in edge):
        warnings.append("Edge staple holes reach into the plate grid; increase the margin, "
                        "the distance from the corner or reduce the hole size.")
    if any(not _inside(shape_bbox(h), sheet_box) for h in edge):
        warnings.append("Edge staple holes extend past the edge of the sheet.")
    for row, col in skipped:
        x, y, w, h = grid.plate_rect(row, col)
        if any(not _inside(shape_bbox(hole), (x, y, x + w, y + h)) for hole in plate_staples(s, grid, [(row, col)])):
            warnings.append("Staple holes in skipped plates extend past the plate edges.")
            break

    if s.gcode_staples_enabled and edge + cell:
        smallest = 2 * min(hole.radius for hole in edge + cell)
        if s.gcode_staples_tool_diameter > smallest + EPS:
            warnings.append(f"G-code: the staple tool ({s.gcode_staples_tool_diameter:g} mm) is wider than the "
                            f"smallest staple hole ({smallest:g} mm), so those holes come out too big.")
    if any(getattr(s, f"gcode_{op}_enabled") for op, _, _ in GCODE_OPS) and s.gcode_plunge_z > s.gcode_safe_z:
        warnings.append("G-code: 'Rapid down to' is above the safe height, so the safe height is used for both.")

    static: dict[str, list[Shape]] = {
        "SHEET": [Polylines([[(0, 0), (s.sheet_width, 0), (s.sheet_width, s.sheet_height), (0, s.sheet_height)]],
                            closed=True)] if s.sheet_outline else [],
        "GRID": grid_lines(grid),
        "STAPLES": edge + cell,
    }

    sheets = []
    chunks = [codes[i:i + len(free)] for i in range(0, len(codes), len(free))] or [[]]
    for number, chunk in enumerate(chunks, 1):
        assigned = dict(zip(free, chunk))  # keeps the fill order
        text: list[Shape] = []
        for (row, col), code in assigned.items():
            sh = shapes[code]
            for copy_, (cx, cy) in enumerate(text_centres(grid.plate_rect(row, col), sh.height, s), 1):
                text.append(Polylines([[(x + cx, y + cy) for x, y in stroke] for stroke in sh.strokes],
                                      copy=copy_, letters=sh.letters))
        plates = [Plate(r, c, grid.plate_rect(r, c), assigned.get((r, c)), (r, c) in skip_all)
                  for r in range(1, grid.rows + 1) for c in range(1, grid.cols + 1)]
        sheets.append(Sheet(number, plates, {**static, "TEXT": text}))

    free_below = s.plate_height - used if s.text_valign == "top" else (s.plate_height - block) / 2
    stats = {
        "codes": len(codes),
        "sheets": len(sheets),
        "plates_per_sheet": len(free),
        "skipped": len(skipped),
        "empty_on_last_sheet": len(free) - len(chunks[-1]),
        "grid": {"cols": grid.cols, "rows": grid.rows, "width": grid.width, "height": grid.height,
                 "x0": grid.x0, "y0": grid.y0},
        "text_block": round(block, 3),
        "free_below_text": round(free_below, 3),
        "widest_text": round(max((sh.width for sh in shapes.values()), default=0.0), 3),
        "room_for_text": room_w,
    }
    return Job(s, codes, grid, sheets, warnings, stats, shapes)


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def slot_outline(slot: Slot) -> tuple[Point, Point, Point, Point]:
    """Corners of a slot, counter-clockwise; the arcs run v1->v2 and v3->v0."""
    (ax, ay), (bx, by), r = slot.a, slot.b, slot.radius
    length = math.hypot(bx - ax, by - ay)
    nx, ny = -(by - ay) / length, (bx - ax) / length
    return (ax - nx * r, ay - ny * r), (bx - nx * r, by - ny * r), (bx + nx * r, by + ny * r), (ax + nx * r, ay + ny * r)


def _num(v: float) -> str:
    text = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def sheet_svg(sheet: Sheet, s: SimpleNamespace, title: str = "", xml_declaration: bool = True) -> str:
    W, H = s.sheet_width, s.sheet_height

    def pt(p: Point) -> str:
        return f"{_num(p[0])},{_num(H - p[1])}"  # SVG has Y pointing down

    def element(shape: Shape) -> str:
        if isinstance(shape, Circle):
            return f'<circle cx="{_num(shape.center[0])}" cy="{_num(H - shape.center[1])}" r="{_num(shape.radius)}"/>'
        if isinstance(shape, Slot):
            v0, v1, v2, v3 = slot_outline(shape)
            r = _num(shape.radius)
            # Counter-clockwise on paper, which is sweep-flag 0 in SVG's Y-down coordinates.
            return f'<path d="M{pt(v0)} L{pt(v1)} A{r},{r} 0 0 0 {pt(v2)} L{pt(v3)} A{r},{r} 0 0 0 {pt(v0)} Z"/>'
        close = " Z" if shape.closed else ""
        return '<path d="' + " ".join("M" + " L".join(pt(p) for p in line) + close for line in shape.lines) + '"/>'

    out = ['<?xml version="1.0" encoding="UTF-8"?>'] if xml_declaration else []
    out.append(f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
               f'width="{_num(W)}mm" height="{_num(H)}mm" viewBox="0 0 {_num(W)} {_num(H)}">')
    if title:
        out.append(f"  <title>{escape(title)}</title>")
    for name, (_, colour) in LAYERS.items():
        shapes = sheet.layers.get(name)
        if not shapes:
            continue
        out.append(f'  <g id="{name}" class="layer-{name}" inkscape:groupmode="layer" inkscape:label="{name}" '
                   f'fill="none" stroke="{colour}" stroke-width="0.25" stroke-linecap="round" stroke-linejoin="round">')
        out.extend("    " + element(shape) for shape in shapes)
        out.append("  </g>")
    out.append("</svg>")
    return "\n".join(out) + "\n"


def sheet_dxf(sheet: Sheet, s: SimpleNamespace):
    import ezdxf
    from ezdxf import units

    doc = ezdxf.new(s.dxf_version, setup=False)
    r12 = s.dxf_version == "R12"
    if not r12:  # R12 has no unit header
        doc.units = units.MM
    doc.header["$MEASUREMENT"] = 1
    for name, (colour, _) in LAYERS.items():
        doc.layers.add(name, color=colour)
    msp = doc.modelspace()

    def polyline(points, closed: bool, attribs: dict, fmt: str = "xy") -> None:
        if r12:
            msp.add_polyline2d(points, format=fmt, close=closed, dxfattribs=attribs)
        else:
            msp.add_lwpolyline(points, format=fmt, close=closed, dxfattribs=attribs)

    for name in LAYERS:
        attribs = {"layer": name}
        for shape in sheet.layers.get(name, []):
            if isinstance(shape, Circle):
                msp.add_circle(shape.center, shape.radius, dxfattribs=attribs)
            elif isinstance(shape, Slot):
                v0, v1, v2, v3 = slot_outline(shape)
                polyline([(*v0, 0), (*v1, 1), (*v2, 0), (*v3, 1)], True, attribs, "xyb")  # bulge 1 = half circle
            else:
                for line in shape.lines:
                    if len(line) == 2 and not shape.closed:
                        msp.add_line(line[0], line[1], dxfattribs=attribs)
                    else:
                        polyline(line, shape.closed, attribs)
    doc.header["$EXTMIN"] = (0, 0, 0)
    doc.header["$EXTMAX"] = (s.sheet_width, s.sheet_height, 0)
    return doc


def dxf_bytes(doc) -> bytes:
    stream = io.StringIO()
    doc.write(stream)
    return stream.getvalue().encode(doc.output_encoding, errors="replace")


def dwg_available() -> bool:
    try:
        from ezdxf.addons import odafc
        return bool(odafc.is_installed())
    except Exception:
        return False


def dwg_bytes(doc) -> bytes:
    from ezdxf.addons import odafc

    if not odafc.is_installed():
        raise ValueError("DWG export needs the ODA File Converter (https://www.opendesign.com/guestfiles/oda_file_converter)")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sheet.dwg"
        odafc.export_dwg(doc, str(path), version="R2018", replace=True)
        return path.read_bytes()


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.+-]+", "_", name.translate(_FILENAME_CHARS)).strip("._") or "rings"


_FILENAME_CHARS = str.maketrans({"æ": "ae", "ø": "o", "å": "a", "Æ": "AE", "Ø": "O", "Å": "A", "ä": "a", "ö": "o",
                                 "Ä": "A", "Ö": "O", "°": "deg"})
MAX_FILENAME = 150  # characters, without the extension


def file_stem(job: Job, sheet: Sheet, name: str, pattern: str, selected: bool = False, **values: Any) -> str:
    """A file name from a pattern, without the extension. values: the variables only G-code files have.

    What keeps files apart is added when the pattern leaves it out: the sheet number when there are more sheets,
    and "selected", so the G-code for a few rings never replaces that of the whole sheet."""
    s = job.settings
    codes = [p.code for p in sheet.plates if p.code]
    now = time.localtime()
    values = {"preset": job.preset, "name": name, "first": codes[0] if codes else "", "last": codes[-1] if codes else "",
              "codes": len(codes), "sheet": f"{sheet.number:02d}", "sheets": len(job.sheets),
              "plate": f"{_num(s.plate_width)}x{_num(s.plate_height)}", "copies": s.copies,
              "date": time.strftime("%Y-%m-%d", now), "time": time.strftime("%H%M", now),
              "selected": "selected" if selected else "", **values}
    if len(job.sheets) > 1 and "{sheet}" not in pattern:
        pattern += "_sheet{sheet}"
    if "{selected}" not in pattern:
        pattern += "_{selected}"
    text = re.sub(r"\{(\w+)\}", lambda m: str(values[m[1]]).strip() or "\0", pattern)
    text = re.sub(r"[ _.-]*\0", "", text).lstrip(" _.-")
    stem = safe_name(text or name)
    if len(stem) > MAX_FILENAME:
        raise ValueError(f"The file name is {len(stem)} characters long, at most {MAX_FILENAME} are allowed: {stem}")
    return stem


def drawing_stem(job: Job, sheet: Sheet, name: str) -> str:
    return file_stem(job, sheet, name, job.settings.filename_drawing)


def export_name(job: Job, name: str) -> str:
    """For the files of a whole export: the zip, the plate list and the settings."""
    return safe_name(f"{job.preset}_{name}" if job.preset else name)


def default_name(codes: list[str]) -> str:
    if not codes:
        return "rings"
    return safe_name(codes[0] if len(codes) == 1 else f"{codes[0]}-{codes[-1]}")


def sheet_files(job: Job, sheet: Sheet, name: str, formats: set[str],
                plates: set[tuple[int, int]] | None = None,
                letters: set[Letter] = frozenset()) -> dict[str, bytes]:
    title = f"{name} - sheet {sheet.number} of {len(job.sheets)}"
    files = {}
    stem = drawing_stem(job, sheet, name) if formats - {"gcode"} else ""
    if "svg" in formats:
        files[f"{stem}.svg"] = sheet_svg(sheet, job.settings, title).encode("utf-8")
    if formats & {"dxf", "dwg"}:
        doc = sheet_dxf(sheet, job.settings)
        if "dxf" in formats:
            files[f"{stem}.dxf"] = dxf_bytes(doc)
        if "dwg" in formats:
            files[f"{stem}.dwg"] = dwg_bytes(doc)
    if "gcode" in formats:
        files.update(sheet_gcode(job, sheet, name, title, plates, letters))
    return files


def job_files(job: Job, name: str, formats: set[str]) -> dict[str, bytes]:
    """All output files: every sheet, a plate list and the settings used."""
    files: dict[str, bytes] = {}
    for sheet in job.sheets:
        files.update(sheet_files(job, sheet, name, formats))
    table = io.StringIO()
    writer = csv.writer(table)
    writer.writerow(["sheet", "row", "column", "code"])
    for sheet in job.sheets:
        for p in sheet.plates:
            if p.code is not None:
                writer.writerow([sheet.number, p.row, p.col, p.code])
    name = export_name(job, name)
    files[f"{name}_plates.csv"] = table.getvalue().encode("utf-8")
    record = {"codes": job.codes, "preset": job.preset, "settings": vars(job.settings)}
    files[f"{name}_settings.json"] = (json.dumps(record, indent=2) + "\n").encode("utf-8")
    return files


def zip_files(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


# --------------------------------------------------------------------------
# G-code
# --------------------------------------------------------------------------

# (operation, layer, description), in the order the files are meant to be run: the staple holes first, so the
# sheet can be stapled down before the text and the grid are engraved.
GCODE_OPS = (("staples", "STAPLES", "staple holes"), ("text", "TEXT", "text"), ("grid", "GRID", "grid lines"))
STEPOVER = 0.4  # of the tool diameter, between the rings that mill out a staple hole wider than the tool
PECK_CLEARANCE = 0.2  # mm above the bottom of a hole to rapid back down to between pecks
ORIGIN_NAMES = {"top-left": "top-left corner", "top-right": "top-right corner", "bottom-left": "bottom-left corner",
                "bottom-right": "bottom-right corner", "center": "centre"}


def gcode_origin(s: SimpleNamespace) -> Point:
    """Where G-code X0 Y0 is, in sheet coordinates."""
    x = {"left": 0.0, "right": s.sheet_width}.get(s.gcode_origin.partition("-")[2], s.sheet_width / 2)
    y = {"bottom": 0.0, "top": s.sheet_height}.get(s.gcode_origin.partition("-")[0], s.sheet_height / 2)
    return x, y


def _op_settings(s: SimpleNamespace, op: str) -> SimpleNamespace:
    prefix = f"gcode_{op}_"
    return SimpleNamespace(**{k[len(prefix):]: v for k, v in vars(s).items() if k.startswith(prefix)})


def _pass_depths(depth: float, step: float) -> list[float]:
    """Equally spaced pass depths down to the full depth."""
    n = max(1, math.ceil(depth / step - EPS)) if step > 0 else 1
    return [depth * k / n for k in range(1, n + 1)]


# Comments are kept to plain ASCII, which every controller accepts.
_COMMENT_CHARS = str.maketrans({"(": "[", ")": "]", "°": " deg", "æ": "ae", "ø": "o", "å": "a", "Æ": "AE", "Ø": "O",
                                "Å": "A", "×": "x"})


def _gcode_comment(text: str) -> str:
    return "(" + text.translate(_COMMENT_CHARS).encode("ascii", "replace").decode() + ")"


def dwell(style: str, seconds: float) -> str:
    """G4 written the way the controller reads it (see the gcode_dwell setting)."""
    if style == "G4 P milliseconds":
        return f"G4 P{round(seconds * 1000)}"
    letter = "X" if style == "G4 X seconds" else "P"
    return f"G4 {letter}{_num(seconds)}"


class _Program:
    """The moves of one G-code file.

    Takes sheet coordinates, with Z0 at the top of the material and negative Z into it, and writes them
    relative to the chosen origin. Travel between cuts only ever happens at the safe height."""

    def __init__(self, s: SimpleNamespace):
        self.s = s
        self.origin = gcode_origin(s)
        self.safe_z = s.gcode_safe_z
        self.plunge_z = min(s.gcode_plunge_z, s.gcode_safe_z)
        self.lines: list[str] = []
        self.x: float | None = None  # unknown until the first move
        self.y: float | None = None
        self.z: float | None = None
        self.feed: float | None = None
        self.rpm = 0
        self.minutes = 0.0

    @property
    def xy(self) -> Point:
        """Where the tool is, or the origin before the first move (where the machine was most likely zeroed)."""
        return self.origin if self.x is None else (self.x, self.y)

    def comment(self, text: str) -> None:
        self.lines.append(_gcode_comment(text))

    def _emit(self, code: str, words: list[str], feed: float | None) -> None:
        if feed is not None and feed != self.feed:
            words.append(f"F{round(feed)}")
            self.feed = feed
        self.lines.append(" ".join([code, *words]))

    def _go(self, code: str, x: float | None, y: float | None, z: float | None, feed: float | None) -> float:
        """A straight move, leaving out the axes that do not change. Returns its length."""
        old = (self.x, self.y, self.z)
        new = tuple(o if v is None else v for v, o in zip((x, y, z), old))
        offsets = (*self.origin, 0.0)
        words = [f"{axis}{_num(v - off)}" for axis, v, o, off in zip("XYZ", new, old, offsets)
                 if v is not None and (o is None or abs(v - o) > EPS)]
        if not words:
            return 0.0
        self._emit(code, words, feed)
        length = math.dist(old, new) if None not in old else 0.0
        self.x, self.y, self.z = new
        return length

    def rapid(self, x: float | None = None, y: float | None = None, z: float | None = None) -> None:
        self._go("G0", x, y, z, None)

    def cut(self, x: float | None = None, y: float | None = None, z: float | None = None, *, feed: float) -> None:
        self.minutes += self._go("G1", x, y, z, feed) / feed

    def arc(self, ccw: bool, x: float, y: float, centre: Point, *, feed: float, z: float | None = None) -> None:
        """G3 (counter-clockwise) or G2 to (x, y) around centre; a full circle when (x, y) is where it starts."""
        cx, cy = centre
        a0 = math.atan2(self.y - cy, self.x - cx)
        a1 = math.atan2(y - cy, x - cx)
        sweep = ((a1 - a0) if ccw else (a0 - a1)) % math.tau
        if sweep < 1e-9:
            sweep = math.tau
        dz = 0.0 if z is None else z - self.z
        self.minutes += math.hypot(math.hypot(self.x - cx, self.y - cy) * sweep, dz) / feed
        words = [f"X{_num(x - self.origin[0])}", f"Y{_num(y - self.origin[1])}"]
        if z is not None:
            words.append(f"Z{_num(z)}")
        words += [f"I{_num(cx - self.x)}", f"J{_num(cy - self.y)}"]
        self._emit("G3" if ccw else "G2", words, feed)
        self.x, self.y, self.z = x, y, (self.z if z is None else z)

    def lift(self) -> None:
        """Up to the safe height, unless already higher (after a pause)."""
        if self.z is None or self.z < self.safe_z - EPS:
            self.rapid(z=self.safe_z)

    def travel(self, x: float, y: float) -> None:
        """Lift to the safe height, move above (x, y) and drop to where plunging starts."""
        self.lift()
        self.rapid(x, y)
        self.rapid(z=self.plunge_z)

    def spindle(self, rpm: int) -> None:
        if rpm == self.rpm:
            return
        self.lift()
        if rpm:
            self.lines.append(f"M3 S{rpm}")
            if self.s.gcode_spinup > 0:
                self.lines.append(dwell(self.s.gcode_dwell, self.s.gcode_spinup))
                self.minutes += self.s.gcode_spinup / 60
        else:
            self.lines.append("M5")
        self.rpm = rpm

    def pause(self, note: str) -> None:
        """Lift, stop the spindle and wait (then M0 if set), and start the spindle again where it was."""
        rpm = self.rpm
        self.lift()
        self.rapid(z=max(self.s.gcode_pause_z, self.safe_z))
        self.comment(f"Pause: {note}")
        self.spindle(0)
        if self.s.gcode_pause_seconds > 0:
            self.lines.append(dwell(self.s.gcode_dwell, self.s.gcode_pause_seconds))
            self.minutes += self.s.gcode_pause_seconds / 60
        if self.s.gcode_pause_stop:
            self.lines.append("M0")
        self.spindle(rpm)


def _nearest_first(shapes: list[Shape], g: _Program):
    """Shapes in a short travel order: always the one whose bounding box is closest to the tool next."""
    boxes = [shape_bbox(shape) for shape in shapes]
    left = list(range(len(shapes)))
    while left:
        x, y = g.xy

        def distance(i: int) -> float:
            x0, y0, x1, y1 = boxes[i]
            dx, dy = max(x0 - x, 0.0, x - x1), max(y0 - y, 0.0, y - y1)
            return dx * dx + dy * dy

        i = min(left, key=distance)
        left.remove(i)
        yield shapes[i]


def _plate_of(grid: Grid, shape: Shape) -> tuple[int, int]:
    """(row, column) of the plate the middle of a shape is in, e.g. one copy of a code."""
    x0, y0, x1, y1 = shape_bbox(shape)
    col = min(grid.cols, max(1, int(((x0 + x1) / 2 - grid.x0) // grid.plate_w) + 1))
    row = min(grid.rows, max(1, int(((y0 + y1) / 2 - grid.y0) // grid.plate_h) + 1))
    return row, col


def plate_edges(grid: Grid, plates: set[tuple[int, int]]) -> list[Shape]:
    """The outlines of some plates as straight lines: an edge two of them share is cut once, and edges that
    continue each other are joined into one line."""
    across: dict[int, set[int]] = {}  # horizontal line number (0 = bottom of the grid) -> columns along it
    up: dict[int, set[int]] = {}  # vertical line number (0 = left of the grid) -> rows along it
    for row, col in plates:
        for line in (row - 1, row):
            across.setdefault(line, set()).add(col)
        for line in (col - 1, col):
            up.setdefault(line, set()).add(row)

    def runs(cells: set[int]) -> list[list[int]]:
        """Numbers that follow each other, as [first, last]."""
        out: list[list[int]] = []
        for cell in sorted(cells):
            if out and cell == out[-1][1] + 1:
                out[-1][1] = cell
            else:
                out.append([cell, cell])
        return out

    lines: list[Shape] = []
    for line, cols in sorted(across.items()):
        y = grid.y0 + line * grid.plate_h
        for a, b in runs(cols):
            lines.append(Polylines([[(grid.x0 + (a - 1) * grid.plate_w, y), (grid.x0 + b * grid.plate_w, y)]]))
    for line, rows in sorted(up.items()):
        x = grid.x0 + line * grid.plate_w
        for a, b in runs(rows):
            lines.append(Polylines([[(x, grid.y0 + (a - 1) * grid.plate_h), (x, grid.y0 + b * grid.plate_h)]]))
    return lines


def _text_in_order(job: Job, shapes: list[Shape], g: _Program):
    """The engraved codes in the order set by gcode_text_order. Each shape is one copy of a code; the plate it
    belongs to is the one its middle is in. None between them marks where a pause may go: after each plate,
    after each row with row by row, and anywhere in free order."""
    order = job.settings.gcode_text_order
    if order == "free":
        for shape in _nearest_first(shapes, g):
            yield shape
            yield None
        return
    rows: dict[int, dict[int, list[Shape]]] = {}
    for shape in shapes:
        row, col = _plate_of(job.grid, shape)
        rows.setdefault(row, {}).setdefault(col, []).append(shape)
    for i, row in enumerate(sorted(rows)):  # bottom row first
        if order == "row by row":
            yield from _nearest_first([shape for plate in rows[row].values() for shape in plate], g)
            yield None
        else:  # plate by plate, along the row and back along the next one
            for col in sorted(rows[row], reverse=i % 2 == 1):
                yield from _nearest_first(rows[row][col], g)
                yield None


def _text_with_pauses(job: Job, shapes: list[Shape], g: _Program):
    """The codes in order, pausing (g.pause) every gcode_pause_every plates. The work is counted in copies, so
    a pause never comes in the middle of a plate (or a row), and never after the last one."""
    every = job.settings.gcode_pause_every * job.settings.copies
    done, due = 0, False
    for shape in _text_in_order(job, shapes, g):
        if shape is None:
            due = every > 0 and done >= every
            continue
        if due:
            g.pause(f"{done // job.settings.copies} plates since the last pause")
            done, due = 0, False
        done += 1
        yield shape


def _strokes_nearest_first(shape: Polylines, g: _Program):
    """The strokes of a shape, each started from whichever end is closer to the tool."""
    strokes = [line + line[:1] if shape.closed else list(line) for line in shape.lines]
    while strokes:
        here = g.xy
        i = min(range(len(strokes)), key=lambda i: min(math.dist(here, strokes[i][0]), math.dist(here, strokes[i][-1])))
        stroke = strokes.pop(i)
        yield stroke if math.dist(here, stroke[0]) <= math.dist(here, stroke[-1]) else stroke[::-1]


def _enter(g: _Program, path: list[Point], z: float, o: SimpleNamespace) -> None:
    """Go down to z at the start of path, ramping out along its first segment and back at the ramp angle.

    Plunges straight down through the air to the top of the material, and wherever there is no segment to ramp
    along. When the segment is too short for the ramp angle, the ramp is steeper. Ramps never go down faster
    than the plunge rate."""
    if g.z > 0:
        g.cut(z=0.0, feed=o.plunge)
    angle = g.s.gcode_ramp_angle
    if angle <= 0 or len(path) < 2 or z >= g.z or math.dist(path[0], path[1]) < EPS:
        g.cut(z=z, feed=o.plunge)
        return
    (x0, y0), (x1, y1) = path[0], path[1]
    half = (g.z - z) / 2
    run = min(half / math.tan(math.radians(min(angle, 89.0))), math.dist(path[0], path[1]))
    feed = _ramp_feed(o, math.hypot(run, half), half)
    t = run / math.dist(path[0], path[1])
    g.cut(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, g.z - half, feed=feed)
    g.cut(x0, y0, z, feed=feed)


def _ramp_feed(o: SimpleNamespace, length: float, drop: float) -> float:
    """Feed rate for a move of this length that goes down by drop, so the tool goes down at most at the plunge
    rate. Rounded down, as feed rates are written as whole numbers."""
    return min(o.feed, math.floor(o.plunge * length / drop))


def _engrave(g: _Program, points: list[Point], depths: list[float], o: SimpleNamespace) -> None:
    """Cut along a line. Open lines go back and forth, one pass per depth, without lifting in between."""
    closed = len(points) > 2 and math.dist(points[0], points[-1]) < EPS
    g.travel(*points[0])
    for k, depth in enumerate(depths):
        path = points if closed or k % 2 == 0 else points[::-1]
        _enter(g, path, -depth, o)
        for x, y in path[1:]:
            g.cut(x, y, feed=o.feed)
    g.lift()


def _drill(g: _Program, point: Point, depths: list[float], o: SimpleNamespace) -> None:
    g.travel(*point)
    for k, depth in enumerate(depths):
        if k:  # peck: lift out to clear the chips, then rapid back down to just above the bottom
            g.rapid(z=g.plunge_z)
            g.rapid(z=min(-depths[k - 1] + PECK_CLEARANCE, g.plunge_z))
        g.cut(z=-depth, feed=o.plunge)
    g.lift()


def _mill_hole(g: _Program, shape: Circle | Slot, depths: list[float], o: SimpleNamespace, ccw: bool) -> None:
    """A staple hole. When the tool is as wide as the hole it plunges (or cuts along the slot); otherwise each pass
    mills rings from the middle out, the last one finishing the edge. Round holes are entered with one turn of a
    helix per pass, slots with a ramp."""
    slot = isinstance(shape, Slot)
    a, b = (shape.a, shape.b) if slot else (shape.center, shape.center)
    tool_r = o.tool_diameter / 2
    edge = shape.radius - tool_r
    if edge < 0.01:
        if slot:
            _engrave(g, [a, b], depths, o)
        else:
            _drill(g, a, depths, o)
        return

    rings = [edge]
    while rings[-1] > tool_r:  # the middle is not cut yet
        rings.append(max(rings[-1] - STEPOVER * o.tool_diameter, 0.0))
    rings.reverse()

    def start(r: float) -> Point:
        if not slot:
            return (a[0] + r, a[1])
        return slot_outline(Slot(a, b, r))[0] if r > 0 else a

    def ring(r: float) -> None:
        if not slot:
            if r > 0:
                g.arc(ccw, *start(r), a, feed=o.feed)
        elif r <= 0:
            g.cut(*b, feed=o.feed)
            g.cut(*a, feed=o.feed)
        else:
            v0, v1, v2, v3 = slot_outline(Slot(a, b, r))  # counter-clockwise from v0
            if ccw:
                g.cut(*v1, feed=o.feed)
                g.arc(True, *v2, b, feed=o.feed)
                g.cut(*v3, feed=o.feed)
                g.arc(True, *v0, a, feed=o.feed)
            else:
                g.arc(False, *v3, a, feed=o.feed)
                g.cut(*v2, feed=o.feed)
                g.arc(False, *v1, b, feed=o.feed)
                g.cut(*v0, feed=o.feed)

    for k, depth in enumerate(depths):
        for i, r in enumerate(rings):
            if i == 0 and k == 0:
                g.travel(*start(r))
            else:  # out to the next ring, or back to the first one through what is already cut
                g.cut(*start(r), feed=o.feed)
            if i == 0:
                if slot:  # ramp along the straight side
                    _enter(g, list(slot_outline(Slot(a, b, r))[:2]) if r > 0 else [a, b], -depth, o)
                elif r <= 0:
                    g.cut(z=-depth, feed=o.plunge)
                else:
                    top = -depths[k - 1] if k else 0.0
                    g.cut(z=top, feed=o.plunge)
                    drop = top + depth
                    g.arc(ccw, *start(r), a, z=-depth, feed=_ramp_feed(o, math.hypot(math.tau * r, drop), drop))
            ring(r)
    g.lift()


def _gcode_program(job: Job, sheet: Sheet, title: str, tool: int, ops: list[tuple[str, str, str]]) -> str:
    s = job.settings
    g = _Program(s)
    names = []
    for op, layer, label in ops:
        o = _op_settings(s, op)
        names.append(o.tool_name)
        depths = _pass_depths(o.depth, o.step)
        g.comment(f"{label.capitalize()}: {_num(o.depth)} mm deep in {len(depths)} pass{'es' if len(depths) > 1 else ''}, "
                  f"feed {_num(o.feed)} mm/min, plunge {_num(o.plunge)} mm/min")
        g.spindle(o.rpm)
        if layer == "STAPLES":
            for shape in _nearest_first(sheet.layers[layer], g):
                _mill_hole(g, shape, depths, o, s.gcode_direction == "climb")
        else:
            shapes = sheet.layers[layer]
            for shape in _text_with_pauses(job, shapes, g) if layer == "TEXT" else _nearest_first(shapes, g):
                for stroke in _strokes_nearest_first(shape, g):
                    _engrave(g, stroke, depths, o)
    g.lift()
    g.spindle(0)
    park_x, park_y = s.gcode_park_x, s.gcode_park_y
    g.rapid(None if park_x is None else park_x + g.origin[0], None if park_y is None else park_y + g.origin[1])
    g.lines.append("M30")

    tool_names = " / ".join(n for n in dict.fromkeys(names) if n)
    head = [
        _gcode_comment(title),
        _gcode_comment(f"Tool {tool}" + (f": {tool_names}" if tool_names else "")),
        _gcode_comment(f"X0 Y0 = {ORIGIN_NAMES[s.gcode_origin]} of the sheet, Z0 = top of the material, units mm"),
        _gcode_comment(f"About {max(1, round(g.minutes))} min at the set feeds, plus rapid moves"),
        "G21 G90 G17 G94",  # millimetres, absolute coordinates, XY plane for arcs, feed in mm/min
    ]
    return "\n".join(head + g.lines) + "\n"


def _picked_text(job: Job, sheet: Sheet, plates: set[tuple[int, int]], letters: set[Letter]) -> list[Shape]:
    """The text of whole plates, and of other plates only the given letters."""
    out: list[Shape] = []
    for shape in sheet.layers.get("TEXT", []):
        row, col = _plate_of(job.grid, shape)
        if (row, col) in plates:
            out.append(shape)
            continue
        lines = [line for line, i in zip(shape.lines, shape.letters) if (row, col, shape.copy, i) in letters]
        if lines:
            out.append(Polylines(lines, copy=shape.copy))
    return out


def _picked_names(sheet: Sheet, plates: set[tuple[int, int]], letters: set[Letter]) -> list[str]:
    """What is picked, for the header of the file: PL37 (1:1), or PL37 (1:1) copy 2 = _L_7 for some letters."""
    copies: dict[tuple[int, int, int], set[int]] = {}
    for row, col, copy_, i in letters:
        copies.setdefault((row, col, copy_), set()).add(i)
    names = []
    for p in sheet.plates:
        if not p.code:
            continue
        if (p.row, p.col) in plates:
            names.append(f"{p.code} ({p.row}:{p.col})")
            continue
        for (_, _, copy_), picked in sorted(c for c in copies.items() if c[0][:2] == (p.row, p.col)):
            mask = "".join(ch if i in picked else "_" for i, ch in enumerate(p.code, 1))
            names.append(f"{p.code} ({p.row}:{p.col}) copy {copy_} = {mask}")
    return names


def _gcode_groups(job: Job, sheet: Sheet) -> list[tuple[int, int, list[tuple[str, str, str]]]]:
    """The G-code files of a sheet as (file number, tool, operations): operations with the same tool share one."""
    s = job.settings
    groups: dict[int, list[tuple[str, str, str]]] = {}
    for op, layer, label in GCODE_OPS:
        if getattr(s, f"gcode_{op}_enabled") and sheet.layers.get(layer):
            groups.setdefault(getattr(s, f"gcode_{op}_tool"), []).append((op, layer, label))
    return [(number, tool, ops) for number, (tool, ops) in enumerate(groups.items(), 1)]


def _gcode_filenames(job: Job, sheet: Sheet, name: str, groups: list[tuple[int, int, list[tuple[str, str, str]]]],
                     selected: bool = False) -> list[str]:
    """A name for each of these files; the file number is added when the pattern gives two of them the same."""
    s = job.settings
    stems = []
    for number, tool, ops in groups:
        o = [_op_settings(s, op) for op, _, _ in ops]

        def joined(values: list[str]) -> str:
            return "+".join(dict.fromkeys(values))

        stems.append(file_stem(
            job, sheet, name, s.filename_gcode, selected, number=number, ops="+".join(op for op, _, _ in ops), tool=tool,
            tool_name=joined([x.tool_name for x in o if x.tool_name]),
            **{key: joined([_num(getattr(x, key)) for x in o]) for key in ("rpm", "feed", "plunge", "depth", "step")}))
    counts = Counter(stem.lower() for stem in stems)  # Windows shares ignore case
    return [f"{stem}_{number}" + f".{s.gcode_extension}" if counts[stem.lower()] > 1 else f"{stem}.{s.gcode_extension}"
            for stem, (number, _, _) in zip(stems, groups)]


def gcode_filenames(job: Job, sheet: Sheet, name: str) -> list[str]:
    """What the G-code files of a whole sheet will be called."""
    return _gcode_filenames(job, sheet, name, _gcode_groups(job, sheet))


def sheet_gcode(job: Job, sheet: Sheet, name: str, title: str, plates: set[tuple[int, int]] | None = None,
                letters: set[Letter] = frozenset()) -> dict[str, bytes]:
    """One file per tool, in the order of GCODE_OPS; operations sharing a tool number share a file.

    With plates, only the text and the plate outlines of those plates (row, column), for engraving some rings
    again: the staple holes are left out, and the files are named as the full ones with "selected" in the name.
    letters adds single letters of other plates, without the outlines of those plates."""
    groups = _gcode_groups(job, sheet)  # numbered as in the full export
    if plates is not None:
        letters = {letter for letter in letters if letter[:2] not in plates}
        if not plates and not letters:
            raise ValueError("Select at least one plate or letter to make G-code for")
        sheet = Sheet(sheet.number, sheet.plates, {
            "TEXT": _picked_text(job, sheet, plates, letters),
            "GRID": plate_edges(job.grid, plates),
        })
        codes = _picked_names(sheet, plates, letters)
        counts = [f"{len(picked)} {what}{'s' if len(picked) > 1 else ''}"
                  for picked, what in ((plates, "plate"), (letters, "letter")) if picked]
        title += f": selected {' and '.join(counts)}"
        groups = [(number, tool, [o for o in ops if sheet.layers.get(o[1])]) for number, tool, ops in groups]
        groups = [group for group in groups if group[2]]
    files = {}
    for filename, (_, tool, ops) in zip(_gcode_filenames(job, sheet, name, groups, plates is not None), groups):
        label = " and ".join(label for _, _, label in ops)
        program = _gcode_program(job, sheet, f"{title}: {label}", tool, ops)
        if plates is not None:  # which rings these are, in comment lines short enough for any controller
            listed = textwrap.wrap(", ".join(codes) or "none", 60)
            program = "\n".join([program.split("\n", 1)[0], *(_gcode_comment(f"Plates: {line}") for line in listed),
                                 program.split("\n", 1)[1]])
        files[filename] = program.encode("ascii")
    return files


# --------------------------------------------------------------------------
# Fonts and presets
# --------------------------------------------------------------------------

def available_fonts() -> list[str]:
    return sorted(p.name for p in FONTS_DIR.iterdir() if p.suffix.lower() in (".json", ".svg"))


_font_cache: dict[Path, tuple[float, StrokeFont]] = {}


def get_font(name: str) -> StrokeFont:
    """Load a font by file name (from fonts/) or path; reloaded when the file changes."""
    path = Path(name).expanduser()
    if not path.is_file():
        path = FONTS_DIR / name
    if not path.is_file():
        raise ValueError(f"Font not found: {name} (available: {', '.join(available_fonts())})")
    mtime = path.stat().st_mtime
    cached = _font_cache.get(path)
    if cached is None or cached[0] != mtime:
        cached = _font_cache[path] = (mtime, load_font(path))
    return cached[1]


def load_presets(path: Path = PRESETS_FILE) -> dict[str, dict[str, Any]]:
    if not path.exists():
        path = DEFAULT_PRESETS_FILE
        if not path.exists():
            return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_presets(presets: dict[str, dict[str, Any]], path: Path = PRESETS_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(presets, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

EXAMPLES = """\
examples:
  %(prog)s -p "PL series 40x115 (photo)" PL37..PM02
  %(prog)s -p "PL series 40x115 (photo)" -f codes.txt -s copies=3 -s skip_cells=2:5,2:10
  %(prog)s -c output/PL37-PM02_settings.json        # repeat an earlier run
  %(prog)s --list-settings
"""


FORMATS = {"svg", "dxf", "dwg", "gcode"}


def _parse_value(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate SVG/DXF engraving sheets for colour-ring plates.",
                                 epilog=EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("codes", nargs="*", help="codes and ranges, e.g. PL37..PM02 AB12")
    ap.add_argument("-f", "--codes-file", help="text file with codes (one per line, or separated by commas/spaces)")
    ap.add_argument("-p", "--preset", help="preset name from presets.json")
    ap.add_argument("-c", "--config", help="JSON settings file, e.g. a *_settings.json written by an earlier run")
    ap.add_argument("-s", "--set", action="append", default=[], metavar="KEY=VALUE", help="override a setting")
    ap.add_argument("-o", "--out-dir", default="output", help="output directory (default: output)")
    ap.add_argument("-n", "--name", help="file name prefix (default: first-last code)")
    ap.add_argument("--formats", default="svg,dxf,gcode",
                    help="comma separated: svg, dxf, dwg, gcode (default: svg,dxf,gcode)")
    ap.add_argument("--list-presets", action="store_true", help="list presets and exit")
    ap.add_argument("--list-settings", action="store_true", help="list all settings with defaults and exit")
    args = ap.parse_args(argv)

    if args.list_presets:
        for name in load_presets():
            print(name)
        return 0
    if args.list_settings:
        for f in FIELDS:
            default = format_cells(f.default) if f.kind == "cells" else f.default
            print(f"{f.key:22} {str(default):18} {f.label}" + (f" - {f.help}" if f.help else ""))
        return 0

    try:
        raw: dict[str, Any] = {}
        config_codes: list[str] = []
        preset_name = args.preset or ""
        if args.preset:
            presets = load_presets()
            if args.preset not in presets:
                raise ValueError(f"Unknown preset '{args.preset}'. Available: {', '.join(presets) or 'none'}")
            raw.update(presets[args.preset])
        if args.config:
            data = json.loads(Path(args.config).read_text(encoding="utf-8"))
            if "settings" in data:
                config_codes = data.get("codes", [])
                preset_name = preset_name or str(data.get("preset") or "")
                data = data["settings"]
            raw.update(data)
        for item in args.set:
            key, sep, value = item.partition("=")
            if not sep:
                raise ValueError(f"--set expects KEY=VALUE, got '{item}'")
            raw[key.strip()] = _parse_value(value.strip())

        settings, warnings = normalize_settings(raw)
        text = " ".join(args.codes)
        if args.codes_file:
            text += "\n" + Path(args.codes_file).read_text(encoding="utf-8")
        codes = parse_codes(text, settings.range_skip_letters) if text.strip() else list(config_codes)
        if not codes:
            raise ValueError("No codes given (pass them as arguments or with --codes-file)")
        formats = {f.strip().lower() for f in args.formats.split(",") if f.strip()}
        if formats - FORMATS:
            raise ValueError(f"Unknown format(s): {', '.join(sorted(formats - FORMATS))}")

        job = build_job(codes, settings)
        job.preset = preset_name
        name = safe_name(args.name) if args.name else default_name(codes)
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        for filename, data in job_files(job, name, formats).items():
            (out_dir / filename).write_bytes(data)
            print(out_dir / filename)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    st = job.stats
    print(f"{st['codes']} codes on {st['sheets']} sheet(s): {st['grid']['cols']} x {st['grid']['rows']} plates, "
          f"{st['skipped']} skipped, {st['plates_per_sheet']} per sheet", file=sys.stderr)
    for warning in warnings + job.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
