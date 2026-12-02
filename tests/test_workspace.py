"""The workspace shared between devices, and the code history."""

import pytest

import generate_sheets as gs
import webapp
import workspace


@pytest.fixture(autouse=True)
def fresh_files():
    for path in (workspace.WORKSPACE_FILE, workspace.HISTORY_FILE, gs.PRESETS_FILE):
        path.unlink(missing_ok=True)
    yield
    for path in (workspace.WORKSPACE_FILE, workspace.HISTORY_FILE, gs.PRESETS_FILE):
        path.unlink(missing_ok=True)


@pytest.fixture
def client():
    return webapp.app.test_client()


@pytest.fixture
def settings(client):
    return next(iter(client.get("/api/presets").get_json().values()))


def test_workspace_is_shared_between_devices(client):
    empty = client.get("/api/workspace").get_json()
    assert empty["version"] == 0 and empty["state"] is None

    state = {"codes": "PL37..PL40", "name": "", "preset": "x", "settings": {"copies": 3}, "sheet": 1,
             "selecting": True, "plates": ["1:2"]}
    saved = client.put("/api/workspace", json={"client": "computer", "state": state}).get_json()
    assert saved["version"] == 1

    phone = client.get("/api/workspace").get_json()
    assert phone["state"] == state and phone["client"] == "computer"
    # Nothing newer: only the version comes back.
    assert "state" not in client.get("/api/workspace?since=1").get_json()

    client.put("/api/workspace", json={"client": "phone", "state": {**state, "codes": "PL41"}})
    newer = client.get("/api/workspace?since=1").get_json()
    assert newer["version"] == 2 and newer["state"]["codes"] == "PL41" and newer["client"] == "phone"


def test_workspace_rejects_non_objects(client):
    assert client.put("/api/workspace", json={"client": "x", "state": "nope"}).status_code == 400


def test_exports_are_recorded_in_history(client, settings):
    body = {"settings": settings, "codes": "PL37..PL40", "preset": "mine", "name": ""}
    assert client.post("/api/download", json={**body, "format": "svg", "sheet": 1}).status_code == 200
    assert client.post("/api/download", json={**body, "format": "zip"}).status_code == 200

    entries = client.get("/api/history").get_json()["entries"]
    assert len(entries) == 1  # same codes and settings: one entry
    entry = entries[0]
    assert entry["text"] == "PL37..PL40" and entry["codes"] == ["PL37", "PL38", "PL39", "PL40"]
    assert entry["count"] == 4 and entry["first"] == "PL37" and entry["last"] == "PL40"
    assert entry["name"] == "PL37-PL40" and entry["custom_name"] == "" and entry["preset"] == "mine"
    assert entry["actions"] == ["SVG sheet 1", "All sheets (.zip)"]

    client.post("/api/download", json={**body, "codes": "PM01", "name": "redo", "format": "zip"})
    entries = client.get("/api/history").get_json()["entries"]
    assert [e["text"] for e in entries] == ["PM01", "PL37..PL40"]
    assert entries[0]["custom_name"] == "redo"


def test_history_remove_and_clear(client, settings):
    for codes in ("PL37", "PL38"):
        client.post("/api/download", json={"settings": settings, "codes": codes, "format": "zip"})
    first = client.get("/api/history").get_json()
    entries = client.delete(f"/api/history/{first['entries'][0]['id']}").get_json()["entries"]
    assert [e["text"] for e in entries] == ["PL37"]
    assert client.delete("/api/history").get_json()["entries"] == []
    assert client.get("/api/history").get_json()["entries"] == []


def test_history_version_changes(client, settings):
    before = client.get("/api/workspace").get_json()["history"]
    client.post("/api/download", json={"settings": settings, "codes": "PL37", "format": "zip"})
    assert client.get("/api/workspace").get_json()["history"] != before
