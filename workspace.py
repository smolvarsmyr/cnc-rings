"""What the web interface is working on, shared by every device that opens the same installation, and the
history of the codes that were exported.

The workspace is the form as it stands (codes, file name, preset, settings), the sheet on screen and the rings
picked in selection mode. Each browser saves it here as it changes and checks every few seconds for a newer
version, so work started on one device can be finished on another. The last save wins.

The history gets an entry each time codes are downloaded or sent to the CNC, so earlier runs can be loaded
again on any device. Both are kept in the data folder, next to the presets.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import generate_sheets as gs

WORKSPACE_FILE = gs.DATA_DIR / "workspace.json"
HISTORY_FILE = gs.DATA_DIR / "history.json"
HISTORY_LIMIT = 200  # entries kept, newest first
ACTIONS_LIMIT = 20  # actions kept per entry

_lock = threading.Lock()


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------- workspace

def _empty_workspace() -> dict[str, Any]:
    return {"version": 0, "client": "", "updated": None, "state": None}


def load_workspace() -> dict[str, Any]:
    data = _read(WORKSPACE_FILE, None)
    if not isinstance(data, dict) or not isinstance(data.get("version"), int):
        return _empty_workspace()
    return data


def save_workspace(state: Any, client: str) -> dict[str, Any]:
    """Store the state a browser sends and return the new version. The state is kept as the browser sends it:
    it is only ever read back by the browser, and the settings in it are checked when it generates."""
    if not isinstance(state, dict):
        raise ValueError("workspace: expected an object")
    if len(json.dumps(state)) > 1_000_000:
        raise ValueError("workspace: too large")
    with _lock:
        data = {"version": load_workspace()["version"] + 1, "client": str(client)[:64], "updated": time.time(),
                "state": state}
        _write(WORKSPACE_FILE, data)
    return data


# ---------------------------------------------------------------- history

def load_history() -> list[dict[str, Any]]:
    data = _read(HISTORY_FILE, [])
    return data if isinstance(data, list) else []


def history_version() -> int:
    """Changes whenever the history does, so browsers can tell when to fetch it again."""
    try:
        return HISTORY_FILE.stat().st_mtime_ns
    except OSError:
        return 0


def record(text: str, codes: list[str], name: str, custom_name: str, preset: str, settings: dict[str, Any],
           action: str) -> None:
    """Add an export to the history. name is the file name used, custom_name the one typed in (empty for the
    automatic name), so loading the entry again keeps an automatic name automatic.

    Exporting the same codes with the same settings as the newest entry
    updates that entry, so downloading the SVG, DXF and G-code of one run gives one entry, not three."""
    if not codes:
        return
    text = text.strip()
    now = time.time()
    with _lock:
        history = load_history()
        newest = history[0] if history else None
        if newest and newest.get("text") == text and newest.get("settings") == settings:
            entry = newest
        else:
            entry = {"id": uuid.uuid4().hex[:12], "text": text, "settings": settings, "actions": []}
            history.insert(0, entry)
        entry.update(time=now, count=len(codes), first=codes[0], last=codes[-1], codes=codes, name=name,
                     custom_name=custom_name, preset=preset)
        if action in entry["actions"]:
            entry["actions"].remove(action)
        entry["actions"] = (entry["actions"] + [action])[-ACTIONS_LIMIT:]
        _write(HISTORY_FILE, history[:HISTORY_LIMIT])


def remove(entry_id: str) -> list[dict[str, Any]]:
    with _lock:
        history = [e for e in load_history() if e.get("id") != entry_id]
        _write(HISTORY_FILE, history)
    return history


def clear() -> None:
    with _lock:
        _write(HISTORY_FILE, [])
