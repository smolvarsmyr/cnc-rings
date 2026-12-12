"""Smoke tests: these gate every release, so a commit that breaks generation never reaches the machines."""

import io
import json
import xml.etree.ElementTree as ET

import ezdxf
import pytest

import generate_sheets as gs
import webapp


@pytest.fixture(autouse=True)
def fresh_presets():
    gs.PRESETS_FILE.unlink(missing_ok=True)
    yield
    gs.PRESETS_FILE.unlink(missing_ok=True)


@pytest.fixture
def client():
    return webapp.app.test_client()


@pytest.mark.parametrize("preset", list(gs.load_presets(gs.DEFAULT_PRESETS_FILE)))
def test_default_presets_generate_valid_files(preset):
    settings, _ = gs.normalize_settings(gs.load_presets()[preset])
    job = gs.build_job(gs.parse_codes("PL37..PM02", settings.range_skip_letters), settings)
    files = gs.job_files(job, "test", {"svg", "dxf"})
    assert any(name.endswith(".svg") for name in files) and any(name.endswith(".dxf") for name in files)
    for name, data in files.items():
        if name.endswith(".svg"):
            ET.fromstring(data)
        elif name.endswith(".dxf"):
            doc = ezdxf.read(io.StringIO(data.decode()))
            assert {"TEXT", "GRID", "STAPLES"} <= {layer.dxf.name for layer in doc.layers}


def test_presets_fall_back_to_defaults_and_save_to_data_dir():
    assert gs.load_presets() == json.loads(gs.DEFAULT_PRESETS_FILE.read_text(encoding="utf-8"))
    gs.save_presets({"mine": gs.default_settings()})
    assert gs.PRESETS_FILE.parent == gs.DATA_DIR
    assert list(gs.load_presets()) == ["mine"]


def test_cli(tmp_path):
    preset = next(iter(gs.load_presets()))
    assert gs.main(["-p", preset, "-o", str(tmp_path), "PL37..PL40"]) == 0
    assert list(tmp_path.glob("*.svg")) and list(tmp_path.glob("*.dxf"))


def test_web_generate_and_download(client):
    schema = client.get("/api/schema").get_json()
    assert schema["version"]
    settings = next(iter(client.get("/api/presets").get_json().values()))
    result = client.post("/api/generate", json={"settings": settings, "codes": "PL37..PM02"}).get_json()
    assert result["sheets"] and result["sheets"][0]["svg"].startswith("<svg")
    response = client.post("/api/download", json={"settings": settings, "codes": "PL37..PM02", "format": "zip"})
    assert response.status_code == 200 and response.data[:2] == b"PK"


def test_web_preset_export_import(client):
    exported = json.loads(client.get("/api/presets/export").data)
    client.delete(f"/api/presets/{next(iter(exported))}")
    client.put("/api/presets/export", json={"settings": gs.default_settings()})  # a preset may be named "export"
    merged = client.post("/api/presets/import", json=exported).get_json()
    assert set(merged) == set(exported) | {"export"}
    assert client.delete("/api/presets/export").status_code == 200
    assert client.post("/api/presets/import", json=["not", "presets"]).status_code == 400


def test_preview_snap_targets(client):
    """The measuring tool snaps to these: they must sit where the drawing has them (preview Y is down)."""
    settings = gs.load_presets(gs.DEFAULT_PRESETS_FILE)["PL series 40x115 (photo)"]
    sheet = client.post("/api/generate", json={"settings": settings, "codes": "PL37"}).get_json()["sheets"][0]
    points = {(x, y): kind for x, y, kind in sheet["snap"]["points"]}
    assert points[(0, 0)] == "sheet corner" and points[(20, 600 - 12.5)] == "plate corner"
    assert points[(50, 600 - 6.25)] == "hole centre"  # first staple on the bottom edge
    assert points[(40, 600 - 12.5 - 57.5)] == "plate centre"
    assert [20, 600 - 12.5, 580, 600 - 12.5] in sheet["snap"]["lines"]  # bottom grid line


def test_colours_are_checked_and_kept_in_presets(client):
    s, _ = gs.normalize_settings({"sheet_colour": "#FFF", "text_colour": " #1A2b3C "})
    assert (s.sheet_colour, s.text_colour) == ("#ffffff", "#1a2b3c")
    assert gs.normalize_settings({})[0].sheet_colour == "#151515"
    with pytest.raises(ValueError, match="Text colour"):
        gs.normalize_settings({"text_colour": "red"})
    schema = client.get("/api/schema").get_json()
    assert {f["key"]: f["kind"] for f in schema["fields"]}["sheet_colour"] == "colour"


def grid_for(**settings):
    s, _ = gs.normalize_settings({"sheet_width": 600, "sheet_height": 600, "plate_width": 40, "plate_height": 100,
                                  "margin": 10, **settings})
    return gs.compute_grid(s)


def test_margins_per_edge():
    g = grid_for()  # no edge has its own margin: centred
    assert (g.cols, g.rows, g.x0, g.y0) == (14, 5, 20, 50)
    g = grid_for(margin_left=205, margin_top=130)  # exactly there; the other edges keep the minimum
    assert (g.cols, g.rows, g.x0, g.y0 + g.height) == (9, 4, 205, 470)
    g = grid_for(margin_right=0, margin_bottom=0)
    assert (g.cols, g.x0 + g.width, g.y0) == (14, 600, 0)
    g = grid_for(margin_left=100, margin_right=50)  # both: centred between them
    assert (g.cols, g.x0) == (11, 105)
    with pytest.raises(ValueError, match="No plates fit"):
        grid_for(margin_left=580)


def test_margin_too_big_for_the_columns_warns():
    s, _ = gs.normalize_settings({"columns": 14, "margin_left": 200})
    assert any("larger than the space" in w for w in gs.build_job(["AB1"], s).warnings)


def test_staples_of_another_preset(client):
    presets = gs.load_presets(gs.DEFAULT_PRESETS_FILE)
    body = {"settings": presets["brunnakke-4alpha/num"], "codes": "1000..1683"}
    plain = client.post("/api/generate", json=body).get_json()
    assert plain["other_staples"] is None and plain["sheets"][0]["holed"] == []

    result = client.post("/api/generate", json={**body, "staples_from": "sildemåke"}).get_json()
    other, _ = gs.normalize_settings(presets["sildemåke"])
    own = gs.build_job(["A"], other).sheets[0].layers["STAPLES"]
    holes = result["other_staples"]["holes"]
    assert len(holes) == len(own)
    # 621 mm sheet on a 610 mm one, both with X0 Y0 bottom-left: same distances from that corner
    x0, y0, x1, y1 = gs.shape_bbox(own[0])
    assert holes[0] == pytest.approx([x0, 610 - y1, x1 - x0, y1 - y0, own[0].radius])
    assert result["sheets"][0]["svg"] == plain["sheets"][0]["svg"]  # the drawing itself does not change

    inside = {(p["row"], p["col"]) for p in result["sheets"][0]["plates"] if not p["skipped"] and any(
        x < p["x"] + p["w"] and x + w > p["x"] and y < p["y"] + p["h"] and y + h > p["y"] for x, y, w, h, _ in holes)}
    assert inside and {tuple(c) for c in result["sheets"][0]["holed"]} == inside
    gone = client.post("/api/generate", json={**body, "staples_from": "gone"}).get_json()
    assert gone["other_staples"] is None


def test_other_staples_line_up_at_the_origin():
    big, _ = gs.normalize_settings({"sheet_width": 620, "sheet_height": 640})
    own = gs.build_job(["A"], big).sheets[0].layers["STAPLES"][0].center
    for origin, (dx, dy) in {"bottom-left": (0, 0), "top-right": (-20, -40), "center": (-10, -20)}.items():
        s, _ = gs.normalize_settings({"gcode_origin": origin})
        assert gs.staples_of(big, s)[0].center == pytest.approx((own[0] + dx, own[1] + dy))
