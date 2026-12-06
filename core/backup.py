"""Full backup of the harness, restore, and the deploy package (no Qt).

A backup is a zip: `manifest.json` plus `data/...` — a consistent snapshot of the SQLite database (chats, profiles,
connections WITH their API keys, memory, the Telegram token, settings) and the other files of the data folder
(images, notes, mcp.json, the ComfyUI workflow, the agent certificates with the CA private key). Logs, caches and
the shell's work folder are left out. Nothing is encrypted: the UI warns before every export.

Restore never happens while the app runs: `stage_restore` checks the archive and puts it next to the data folder
as `data_backup/pending_restore.zip`; `apply_pending` (called by app.py before anything opens the data folder) moves
the current data to `data_backup/pre-import-<time>`, unpacks the backup and fixes what depends on the machine
(image paths, Telegram autostart). A deploy package is the program's files plus a backup staged the same way, so
the first start of the unpacked copy restores everything by itself.
"""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path

FORMAT = "saiharness-backup"
VERSION = 1
MANIFEST = "manifest.json"
DB_NAME = "saiharness.db"
PENDING_NAME = "pending_restore.zip"
BACKUP_DIR_NAME = "data_backup"
PACKAGE_FOLDER = "SaiHarness"
VERSION_FILE = "VERSION"

# left out of a backup: logs, caches, temporary work folders, the live database files (a snapshot is taken instead)
# "browser": the browser window's profile and cache (hundreds of MB, files locked while it runs, logins of this
# computer); a restored copy starts with a clean browser. "computer": desktop screenshots of computer use
SKIP_NAMES = {"logs", "crash.log", "steps.log", "web_cache", "shell", "browser", "computer",DB_NAME, DB_NAME + "-journal", DB_NAME + "-wal",
              DB_NAME + "-shm"}
IMAGES = "images"
# left out of a deploy package: environments, runtime data, caches, editor and git folders
PACKAGE_SKIP_DIRS = {".venv", "venv", "data", BACKUP_DIR_NAME, "test_sandbox", "__pycache__", ".git", ".claude",
                     ".idea", ".vscode", ".pytest_cache"}
PACKAGE_SKIP_SUFFIXES = (".pyc", ".pyo", ".env")
PACKAGE_SKIP_FILES = {".env", "Thumbs.db", "Desktop.ini", ".DS_Store"}
RENAME_WAIT = 60.0  # seconds to wait for the previous process to let go of the data folder

TELEGRAM_AUTOSTART_KEY = "telegram_autostart"  # core.telegram.AUTOSTART_KEY, not imported to keep this module light
DEPLOY_README = """SaiHarness deploy package
=========================

1. Put this folder where the program should live.
2. Run Run.cmd. It finds or installs Python, creates .venv, installs the packages and starts the program.
   With an offline\\ folder inside (scripts\\make_offline.ps1) nothing is downloaded: Python and the
   packages come from it. Keep the folder path short (C:\\SaiHarness): PySide6 has very deep file paths.
3. On the first start the settings, chats, connections and keys from the package are restored automatically.

The file data_backup\\pending_restore.zip holds all of that UNENCRYPTED (API keys, the Telegram token,
the agent CA key). It is deleted after the restore; until then keep the package private.
The Telegram bot does not start by itself after the restore: switch it on when the old copy is stopped.
"""


class BackupError(ValueError):
    """The archive is not a backup of this program or is damaged; the text is for the user."""


# ---------------------------------------------------------------- version


def app_version(project_root) -> str:
    """The program's version: the git commit (with a "+changes" mark), else the VERSION file of a package."""
    root = Path(project_root)
    if (root / ".git").exists():
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            commit = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True,
                                    text=True, timeout=10, creationflags=flags).stdout.strip()
            dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
                                   capture_output=True, text=True, timeout=10, creationflags=flags).stdout.strip()
            if commit:
                return commit + ("+changes" if dirty else "")
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        return (root / VERSION_FILE).read_text("utf-8").split()[0]
    except (OSError, IndexError):
        return "unknown"


def default_name(kind: str = "backup") -> str:
    return f"SaiHarness-{kind}-{datetime.now():%Y-%m-%d_%H%M}.zip"


# ---------------------------------------------------------------- backup


def _data_files(data_dir: Path, include_images: bool):
    """(path, name in the archive) of the data folder's files that go into a backup."""
    for path in sorted(data_dir.rglob("*")):
        rel = path.relative_to(data_dir)
        top = rel.parts[0]
        if top in SKIP_NAMES or (top == IMAGES and not include_images) or not path.is_file():
            continue
        yield path, "data/" + rel.as_posix()


def images_size(data_dir) -> int:
    folder = Path(data_dir) / IMAGES
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else 0


def _snapshot_db(db_path: Path, target: Path) -> None:
    """A consistent copy of the live database (the SQLite backup API, not a file copy)."""
    src = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _count(db_file: Path) -> dict:
    con = sqlite3.connect(db_file)
    try:
        out = {}
        for table in ("chats", "messages", "model_profiles", "connections", "memories"):
            try:
                out[table] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                out[table] = 0
        return out
    finally:
        con.close()


def write_backup(zf: zipfile.ZipFile, data_dir, project_root, include_images: bool = True, prefix: str = "") -> dict:
    """Writes a backup into an open zip (under `prefix`); returns the manifest."""
    data_dir = Path(data_dir)
    db_path = data_dir / DB_NAME
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        counts = {}
        if db_path.exists():
            snap = Path(tmp) / DB_NAME
            _snapshot_db(db_path, snap)
            counts = _count(snap)
            zf.write(snap, prefix + "data/" + DB_NAME)
            files.append("data/" + DB_NAME)
        for path, name in _data_files(data_dir, include_images):
            zf.write(path, prefix + name)
            files.append(name)
        manifest = {
            "format": FORMAT,
            "version": VERSION,
            "app_version": app_version(project_root),
            "created": datetime.now().isoformat(timespec="seconds"),
            "host": socket.gethostname(),
            "data_dir": str(data_dir.resolve()),
            "include_images": include_images,
            "counts": counts,
            "files": files,
        }
        zf.writestr(prefix + MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def _atomic_zip(out_path, fill) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=out_path.name + ".", suffix=".tmp", dir=out_path.parent)
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            fill(zf)
        os.replace(tmp, out_path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return out_path


def make_backup(data_dir, out_path, project_root, include_images: bool = True) -> dict:
    """Writes a full backup to `out_path` (atomically). Returns the manifest."""
    result = {}
    _atomic_zip(out_path, lambda zf: result.update(write_backup(zf, data_dir, project_root, include_images)))
    return result


# ---------------------------------------------------------------- reading and checking


def read_manifest(zip_path) -> dict:
    """Checks that the file is a backup of this program and returns its manifest."""
    zip_path = Path(zip_path)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            if MANIFEST not in names:
                raise BackupError("This is not a SaiHarness backup (no manifest.json inside).")
            try:
                manifest = json.loads(zf.read(MANIFEST).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise BackupError("The backup's manifest is damaged.") from None
            if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
                raise BackupError("This is not a SaiHarness backup.")
            version = manifest.get("version")
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise BackupError("The backup has no valid format version.")
            if version > VERSION:
                raise BackupError(f"The backup is from a newer SaiHarness (format {version}); update the program first.")
            for name in names:
                if name != MANIFEST and not _safe_member(name):
                    raise BackupError(f"The backup holds an unexpected path: {name}")
            if "data/" + DB_NAME not in names:
                raise BackupError("The backup has no database.")
            bad = zf.testzip()
            if bad:
                raise BackupError(f"The backup is damaged (file {bad}).")
            return manifest
    except FileNotFoundError:
        raise BackupError(f"File not found: {zip_path}") from None
    except zipfile.BadZipFile:
        raise BackupError("The file is not a zip archive or is damaged.") from None
    except OSError as e:
        raise BackupError(f"Cannot read the file: {e.strerror or e}") from None


def _safe_member(name: str) -> bool:
    """Only plain relative paths under data/ (no absolute paths, no "..", no drive letters)."""
    if not name.startswith("data/") or "\\" in name or ":" in name:
        return False
    parts = name.split("/")
    return all(p not in ("", ".", "..") for p in parts[1:-1]) and parts[-1] not in (".", "..")


def describe(manifest: dict) -> str:
    """A few lines about a backup for confirmation dialogs."""
    c = manifest.get("counts") or {}
    lines = [
        f"Created: {manifest.get('created', '?')} on {manifest.get('host', '?')}",
        f"SaiHarness version: {manifest.get('app_version', '?')}",
        f"Chats: {c.get('chats', 0)}, messages: {c.get('messages', 0)}, model profiles: {c.get('model_profiles', 0)}, "
        f"connections: {c.get('connections', 0)}, memory entries: {c.get('memories', 0)}",
    ]
    if not manifest.get("include_images", True):
        lines.append("Chat images are not included.")
    return "\n".join(lines)


# ---------------------------------------------------------------- restore


def backup_root(data_dir) -> Path:
    return Path(data_dir).resolve().parent / BACKUP_DIR_NAME


def pending_path(data_dir) -> Path:
    return backup_root(data_dir) / PENDING_NAME


def stage_restore(zip_path, data_dir) -> dict:
    """Checks the archive and stages it for the next start. Returns its manifest."""
    manifest = read_manifest(zip_path)
    target = pending_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    shutil.copyfile(zip_path, tmp)
    os.replace(tmp, target)
    return manifest


def _rename_with_wait(src: Path, dst: Path, wait: float) -> None:
    """The previous process may still hold files of the data folder while it exits: retry for a while."""
    deadline = time.monotonic() + wait
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def _fix_database(db_file: Path, old_data_dir: str, new_data_dir: Path) -> list[str]:
    """Adapts a restored database to this machine; returns notes for the user."""
    notes = []
    con = sqlite3.connect(db_file)
    try:
        con.row_factory = sqlite3.Row
        old_images = str(Path(old_data_dir) / IMAGES) if old_data_dir else ""
        new_images = str(new_data_dir.resolve() / IMAGES)
        if old_images and old_images != new_images:
            old_json, new_json = json.dumps(old_images)[1:-1], json.dumps(new_images)[1:-1]
            rows = con.execute("SELECT id, images, content FROM messages WHERE images != '' OR content LIKE ?",
                               (f"%{old_images}%",)).fetchall()
            for r in rows:
                images = (r["images"] or "").replace(old_json, new_json)
                content = (r["content"] or "").replace(old_images, new_images)
                if images != r["images"] or content != r["content"]:
                    con.execute("UPDATE messages SET images=?, content=? WHERE id=?", (images, content, r["id"]))
        try:
            row = con.execute("SELECT value FROM app_settings WHERE key=?", (TELEGRAM_AUTOSTART_KEY,)).fetchone()
            if row and row["value"] == "1":
                con.execute("DELETE FROM app_settings WHERE key=?", (TELEGRAM_AUTOSTART_KEY,))
                notes.append("The Telegram bot will not start by itself: two copies polling one bot conflict. "
                             "Switch it on (Telegram tab) when the old copy is stopped.")
        except sqlite3.Error:
            pass
        try:
            missing = [r["path"] for r in con.execute("SELECT path FROM context_roots ORDER BY path")
                       if not Path(r["path"]).exists()]
            if missing:
                notes.append("These folders of the Files tab do not exist on this computer:\n  " + "\n  ".join(missing))
        except sqlite3.Error:
            pass
        con.commit()
    finally:
        con.close()
    return notes


def apply_pending(data_dir, wait: float = RENAME_WAIT) -> dict | None:
    """Applies a staged restore, if there is one. Call before anything opens the data folder.

    Returns None when nothing was staged, else {"ok": bool, "message": str} for the user."""
    data_dir = Path(data_dir).resolve()
    pending = pending_path(data_dir)
    if not pending.exists():
        return None
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    root = backup_root(data_dir)
    try:
        manifest = read_manifest(pending)
    except BackupError as e:
        failed = root / f"failed_restore-{stamp}.zip"
        os.replace(pending, failed)
        return {"ok": False, "message": f"The staged backup could not be restored: {e}\nIt was moved to {failed}."}
    unpack = data_dir.parent / f".restore-{stamp}"
    previous = root / f"pre-import-{stamp}"
    try:
        shutil.rmtree(unpack, ignore_errors=True)
        with zipfile.ZipFile(pending) as zf:
            for name in zf.namelist():
                if name == MANIFEST or name.endswith("/"):
                    continue
                target = unpack / name[len("data/"):]
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        notes = _fix_database(unpack / DB_NAME, manifest.get("data_dir", ""), data_dir)
        moved = False
        if data_dir.exists():
            root.mkdir(parents=True, exist_ok=True)
            _rename_with_wait(data_dir, previous, wait)
            moved = True
        try:
            _rename_with_wait(unpack, data_dir, wait)
        except BaseException:
            if moved:
                os.replace(previous, data_dir)  # put the old data back
            raise
    except Exception as e:  # noqa: BLE001 - any failure leaves the current data as it was
        shutil.rmtree(unpack, ignore_errors=True)
        failed = root / f"failed_restore-{stamp}.zip"
        try:
            os.replace(pending, failed)
        except OSError:
            pass
        return {"ok": False, "message": f"Restoring the backup failed: {e}\nThe current data was not changed; "
                                        f"the backup was moved to {failed}."}
    pending.unlink(missing_ok=True)
    lines = ["The backup was restored.", describe(manifest)]
    if moved:
        lines.append(f"The previous data was saved to {previous}.")
    lines += notes
    return {"ok": True, "message": "\n\n".join(lines)}


# ---------------------------------------------------------------- deploy package


def _project_files(project_root: Path):
    for dirpath, dirnames, filenames in os.walk(project_root):
        dirnames[:] = sorted(d for d in dirnames if d not in PACKAGE_SKIP_DIRS and not d.startswith(".restore-"))
        for f in sorted(filenames):
            if f in PACKAGE_SKIP_FILES or f.endswith(PACKAGE_SKIP_SUFFIXES) or f == VERSION_FILE:
                continue
            path = Path(dirpath) / f
            yield path, path.relative_to(project_root).as_posix()


def make_package(project_root, data_dir, out_path, include_images: bool = True) -> dict:
    """A zip with the folder SaiHarness/: the program (no .venv, data, .git), a VERSION file, a README and a staged
    backup (data_backup/pending_restore.zip) that the first start restores. Returns the backup's manifest."""
    project_root = Path(project_root).resolve()
    top = PACKAGE_FOLDER + "/"
    result = {}

    def fill(zf):
        for path, rel in _project_files(project_root):
            zf.write(path, top + rel)
        with tempfile.TemporaryDirectory() as tmp:
            inner = Path(tmp) / PENDING_NAME
            result.update(make_backup(data_dir, inner, project_root, include_images))
            zf.write(inner, f"{top}{BACKUP_DIR_NAME}/{PENDING_NAME}")
        zf.writestr(top + VERSION_FILE, f"{result.get('app_version', 'unknown')} {result.get('created', '')}\n")
        zf.writestr(top + "DEPLOY_README.txt", DEPLOY_README.replace("\n", "\r\n"))

    _atomic_zip(out_path, fill)
    return result
