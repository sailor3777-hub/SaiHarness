"""Export and import of model profiles as JSON files (no Qt).

A file holds everything Model Builder configures. The connection is stored by name, with its kind and address
for reference; the API key is never written, so a profile file can be shared. Empty memory rules mean
"the default rules" (core.memory.DEFAULT_RULES), exactly as in the database.
"""
import json
import os
import re
import tempfile
from pathlib import Path

FORMAT = "saiharness-profile"
VERSION = 1
SUFFIX = ".saiprofile.json"
MAX_FILE_BYTES = 5_000_000

# field -> type in the file; the order is the order in the file
_TEXT_FIELDS = ("name", "connection", "base_model", "system_prompt", "memory", "memory_rules", "agent_description")


class ProfileFileError(ValueError):
    """The file is not a profile of this program or cannot be read; the text is for the user."""


def to_dict(profile, connection=None) -> dict:
    """A profile row (sqlite3.Row or dict) and its connection row (or None) -> the file's content."""
    p = dict(profile)
    data = {
        "format": FORMAT,
        "version": VERSION,
        "name": p["name"],
        "connection": p.get("connection") or "",
        "base_model": p.get("base_model") or "",
        "system_prompt": p.get("system_prompt") or "",
        "temperature": float(p.get("temperature", 0.7)),
        "max_tokens": int(p.get("max_tokens", 2048)),
        "max_steps": int(p.get("max_steps", 16)),
        "memory": p.get("memory") or "",
        "memory_rules": p.get("memory_rules") or "",
        "agent_description": p.get("agent_description") or "",
    }
    if connection is not None:
        c = dict(connection)
        data["connection_info"] = {"kind": c.get("kind", ""), "url": c.get("url", "")}  # no api_key, on purpose
    return data


def file_name(profile_name: str) -> str:
    """A safe default file name for a profile."""
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", profile_name).strip(" .") or "profile"
    return stem + SUFFIX


def export_file(path, profile, connection=None) -> Path:
    """Writes the profile atomically (UTF-8, LF). Returns the path."""
    path = Path(path)
    text = json.dumps(to_dict(profile, connection), ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def from_dict(data) -> dict:
    """Checks the file's content and returns the profile fields (the keys of to_dict without format/version)."""
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ProfileFileError("This is not a SaiHarness model profile file.")
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ProfileFileError("The profile file has no valid version.")
    if version > VERSION:
        raise ProfileFileError(f"The profile file is from a newer version of SaiHarness (format {version}); update the program.")
    out = {}
    for key in _TEXT_FIELDS:
        value = data.get(key, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ProfileFileError(f"The field \"{key}\" must be text.")
        out[key] = value
    out["name"] = out["name"].strip()
    if not out["name"]:
        raise ProfileFileError("The profile file has no name.")
    for key, kind, default in (("temperature", float, 0.7), ("max_tokens", int, 2048), ("max_steps", int, 16)):
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ProfileFileError(f"The field \"{key}\" must be a number.")
        if kind is int and value != int(value):
            raise ProfileFileError(f"The field \"{key}\" must be a whole number.")
        out[key] = kind(value)
    info = data.get("connection_info")
    out["connection_info"] = {"kind": str(info.get("kind", "")), "url": str(info.get("url", ""))} \
        if isinstance(info, dict) else {}
    return out


def import_file(path) -> dict:
    """Reads a profile file; raises ProfileFileError with a readable reason."""
    path = Path(path)
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ProfileFileError("The file is too large for a profile.")
        text = path.read_text(encoding="utf-8-sig")
    except ProfileFileError:
        raise
    except FileNotFoundError:
        raise ProfileFileError(f"File not found: {path}") from None
    except UnicodeDecodeError:
        raise ProfileFileError("The file is not UTF-8 text.") from None
    except OSError as e:
        raise ProfileFileError(f"Cannot read the file: {e.strerror or e}") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ProfileFileError(f"The file is not valid JSON (line {e.lineno}).") from None
    return from_dict(data)
