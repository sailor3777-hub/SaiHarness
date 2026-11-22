"""Full backup, restore and deploy package: core/backup.py, the "⋯" menu (ui/backup_menu.py), the restart."""
import json, os, pathlib, shutil, sqlite3, sys, tempfile, time, zipfile
from PySide6.QtWidgets import QApplication
from core import backup, db, images

ok_all = True
def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))

ROOT = pathlib.Path(__file__).resolve().parents[1]
tmp = pathlib.Path(tempfile.mkdtemp())
# argv[1] is ignored on purpose: a backup takes the whole folder of the database, so it gets a folder of its own
data = tmp / "inst" / "data"; data.mkdir(parents=True)
db.DB_PATH = data / "saiharness.db"

# ---- a filled harness ----
db.save_connection("lm", "LM Studio", "http://127.0.0.1:1/v1", "sk-SECRET-KEY")
db.save_profile("Deimos", "lm", "qwen", "sys", 0.6, 999, "", max_steps=9)
chat = db.create_chat("hello") if hasattr(db, "create_chat") else None
img = data / "images" / "a1.png"; img.parent.mkdir(); img.write_bytes(b"\x89PNG fake")
with db.connect() as con:
    if chat is None:
        chat = con.execute("INSERT INTO chats(title) VALUES('hello')").lastrowid
    con.execute("INSERT INTO messages(chat_id, role, content, images) VALUES(?,?,?,?)",
                (chat, "user", "look", images.encode_paths([img])))
    con.execute("INSERT INTO messages(chat_id, role, content) VALUES(?,?,?)",
                (chat, "tool", f"Image saved: {img}"))
db.set_setting("telegram_autostart", "1"); db.set_setting("telegram_token", "123:TOKEN")
db.add_root(str(tmp / "no-such-folder"))
(data / "notes").mkdir(); (data / "notes" / "n.md").write_text("note", "utf-8")
OLD = r"C:\OtherPC\SaiHarness"  # the paths another computer wrote into mcp.json
(data / "mcp.json").write_text(json.dumps({"mcpServers": {
    "toolbox": {"command": OLD + r"\.venv\Scripts\pythonw.exe", "args": [OLD + r"\tools_server.py"],
                "env": {"SAI_DB": OLD + r"\data\saiharness.db", "SAI_NOTES_DIR": OLD + r"\data\notes",
                        "SAI_SHELL_DIR": OLD + r"\data\shell", "SAI_SHELL_WAIT": "30"}, "disabled": False},
    "other": {"command": r"C:\tools\srv.exe", "args": ["--x"]}}}), "utf-8")
(data / "agent").mkdir(); (data / "agent" / "ca_key.pem").write_text("KEY", "utf-8")
(data / "logs").mkdir(); (data / "logs" / "l.txt").write_text("log", "utf-8")
(data / "crash.log").write_text("crash", "utf-8")
(data / "web_cache").mkdir(); (data / "web_cache" / "c").write_text("cache", "utf-8")

# ---- backup ----
out = tmp / "out" / "b.zip"
man = backup.make_backup(data, out, ROOT)
names = set(zipfile.ZipFile(out).namelist())
check("the database, images, notes, mcp.json, agent keys are in the backup",
      {"manifest.json", "data/saiharness.db", "data/images/a1.png", "data/notes/n.md", "data/mcp.json",
       "data/agent/ca_key.pem"} <= names, names)
check("logs, crash.log, web cache are left out", not any(n.startswith(("data/logs", "data/crash", "data/web_cache")) for n in names), names)
check("the manifest: format, version, counts, the old data folder",
      man["format"] == backup.FORMAT and man["counts"]["connections"] == 1 and man["counts"]["model_profiles"] == 1
      and man["counts"]["messages"] == 2 and man["data_dir"] == str(data.resolve()), man)
check("the app version is the git commit", man["app_version"] not in ("", "unknown"), man["app_version"])
snap = tmp / "snap.db"; snap.write_bytes(zipfile.ZipFile(out).read("data/saiharness.db"))
con = sqlite3.connect(snap)
check("the API key is in the backup (unencrypted, by design)", con.execute("SELECT api_key FROM connections").fetchone()[0] == "sk-SECRET-KEY")
con.close()
check("describe() names the counts", "connections: 1" in backup.describe(man), backup.describe(man))
noimg = backup.make_backup(data, tmp / "noimg.zip", ROOT, include_images=False)
check("without images: no images in the archive, the manifest says so",
      not any(n.startswith("data/images") for n in zipfile.ZipFile(tmp / "noimg.zip").namelist()) and not noimg["include_images"]
      and "not included" in backup.describe(noimg))
check("images_size counts the images folder", backup.images_size(data) == img.stat().st_size)

# ---- checks of foreign / broken files ----
def bad(make, word, name):
    p = tmp / "bad.zip"; p.unlink(missing_ok=True); make(p)
    try:
        backup.read_manifest(p); check(name, False, "no error")
    except backup.BackupError as e:
        check(name, word in str(e), str(e))
def zipped(files):
    def make(p):
        with zipfile.ZipFile(p, "w") as z:
            for k, v in files.items(): z.writestr(k, v)
    return make
good_m = json.dumps({"format": backup.FORMAT, "version": 1})
bad(lambda p: p.write_text("not a zip"), "not a zip", "not a zip: refused")
bad(zipped({"x.txt": "1"}), "no manifest", "a zip without manifest: refused")
bad(zipped({"manifest.json": '{"format": "other"}', "data/saiharness.db": ""}), "not a SaiHarness", "a foreign manifest: refused")
bad(zipped({"manifest.json": json.dumps({"format": backup.FORMAT, "version": 9}), "data/saiharness.db": ""}), "newer", "a newer format: refused")
bad(zipped({"manifest.json": good_m}), "no database", "no database: refused")
bad(zipped({"manifest.json": good_m, "data/saiharness.db": "", "../evil.txt": "x"}), "unexpected path", "a path outside: refused")
bad(zipped({"manifest.json": good_m, "data/saiharness.db": "", "data/../x": "x"}), "unexpected path", "data/../: refused")
bad(zipped({"manifest.json": good_m, "data/saiharness.db": "", "data/C:/x": "x"}), "unexpected path", "a drive letter: refused")

# ---- restore into another installation ----
data2 = tmp / "inst2" / "data"; data2.mkdir(parents=True)
(data2 / "old.txt").write_text("old data", "utf-8")
check("no staged restore: nothing happens", backup.apply_pending(data2) is None)
backup.stage_restore(out, data2)
pending = backup.pending_path(data2)
check("staging puts the archive next to the data folder", pending == tmp / "inst2" / "data_backup" / "pending_restore.zip" and pending.exists())
res = backup.apply_pending(data2, wait=1)
check("restore succeeds", res and res["ok"], res)
check("the restored data replaced the folder", (data2 / "notes" / "n.md").exists() and not (data2 / "old.txt").exists())
prev = list((tmp / "inst2" / "data_backup").glob("pre-import-*"))
check("the previous data is kept in data_backup/pre-import-*", len(prev) == 1 and (prev[0] / "old.txt").exists(), prev)
check("the message names the saved previous data", "pre-import-" in res["message"], res["message"])
check("the staged archive is removed", not pending.exists())
con = sqlite3.connect(data2 / "saiharness.db"); con.row_factory = sqlite3.Row
rows = con.execute("SELECT images, content FROM messages ORDER BY id").fetchall()
new_img = str(data2.resolve() / "images" / "a1.png")
check("image paths point to the new data folder", images.decode_paths(rows[0]["images"]) == [new_img], rows[0]["images"])
check("image paths in tool results are rewritten too", rows[1]["content"] == f"Image saved: {new_img}", rows[1]["content"])
check("Telegram autostart is switched off, the token stays",
      con.execute("SELECT value FROM app_settings WHERE key='telegram_autostart'").fetchone() is None
      and con.execute("SELECT value FROM app_settings WHERE key='telegram_token'").fetchone()[0] == "123:TOKEN")
con.close()
check("the message tells about Telegram and the missing folder", "Telegram" in res["message"] and "no-such-folder" in res["message"], res["message"])

# mcp.json from the other computer: the built-in server is pointed at this installation
from core.mcp_manager import load_config, default_config
cfg = load_config(data2 / "mcp.json", data2 / "saiharness.db")
tb, want = cfg["mcpServers"]["toolbox"], default_config(data2 / "saiharness.db")["mcpServers"]["toolbox"]
check("the toolbox gets this interpreter and this tools_server.py", tb["command"] == sys.executable and tb["args"] == want["args"], tb)
check("the toolbox env points at this data folder, extra variables stay",
      all(tb["env"][k] == v for k, v in want["env"].items()) and tb["env"]["SAI_SHELL_WAIT"] == "30" and tb["disabled"] is False, tb)
check("another server is left alone", cfg["mcpServers"]["other"] == {"command": r"C:\tools\srv.exe", "args": ["--x"]})
check("the repair is saved to the file", json.loads((data2 / "mcp.json").read_text("utf-8")) == cfg)
before_text = (data2 / "mcp.json").read_text("utf-8")
load_config(data2 / "mcp.json", data2 / "saiharness.db")
check("a correct config is not rewritten", (data2 / "mcp.json").read_text("utf-8") == before_text)
# a second copy on the same computer: the interpreter exists, but SAI_DB is the other copy's database
cfg2 = json.loads(before_text); cfg2["mcpServers"]["toolbox"]["env"]["SAI_DB"] = str(tmp / "first" / "saiharness.db")
from core.mcp_manager import repair_builtin
check("another copy's database is noticed and fixed", repair_builtin(cfg2, data2 / "saiharness.db")
      and cfg2["mcpServers"]["toolbox"]["env"]["SAI_DB"] == want["env"]["SAI_DB"])

# a broken staged archive: the data stays, the archive is moved away
pending.write_text("broken")
before = sorted(p.name for p in data2.iterdir())
res = backup.apply_pending(data2, wait=1)
check("a broken staged archive: error, data untouched", res and not res["ok"] and sorted(p.name for p in data2.iterdir()) == before, res)
check("the broken archive is moved to failed_restore-*", not pending.exists() and list((tmp / "inst2" / "data_backup").glob("failed_restore-*")))

# the data folder is held by another process: nothing is lost
backup.stage_restore(out, data2)
held = open(data2 / "notes" / "n.md", "rb")
try:
    res = backup.apply_pending(data2, wait=0.5)
finally:
    held.close()
if sys.platform == "win32":
    check("a held data folder: error, the current data is still there", res and not res["ok"] and (data2 / "saiharness.db").exists()
          and not list(data2.parent.glob(".restore-*")), res)

# ---- deploy package ----
pkg = tmp / "pkg" / "p.zip"
pman = backup.make_package(ROOT, data, pkg)
pnames = zipfile.ZipFile(pkg).namelist()
check("the package is one SaiHarness folder", all(n.startswith("SaiHarness/") for n in pnames))
for must in ("app.py", "Run.cmd", "requirements.txt", "core/backup.py", "VERSION", "DEPLOY_README.txt", "data_backup/pending_restore.zip"):
    check(f"the package has {must}", "SaiHarness/" + must in pnames)
for skip in (".venv/", "data/", ".git/", "__pycache__/", "test_sandbox/"):
    check(f"the package has no {skip}", not any(f"/{skip}" in n for n in pnames))
check("no stray backups or .pyc in the package", not any(n.endswith(".pyc") for n in pnames)
      and sum(1 for n in pnames if n.startswith("SaiHarness/data_backup/")) == 1)
deploy = tmp / "deploy"; zipfile.ZipFile(pkg).extractall(deploy)
check("VERSION gives the version without git", backup.app_version(deploy / "SaiHarness") == pman["app_version"], pman["app_version"])
res = backup.apply_pending(deploy / "SaiHarness" / "data", wait=1)
check("the first start of the package restores the data", res and res["ok"] and (deploy / "SaiHarness" / "data" / "saiharness.db").exists(), res)
check("nothing to save on a fresh copy", "previous data" not in res["message"])

# ---- the menu ----
app = QApplication([])
def wait(cond, timeout=30.0):
    t = time.time()
    while not cond() and time.time() - t < timeout: app.processEvents(); time.sleep(0.005)
    app.processEvents(); return cond()
from ui.backup_menu import BackupMenu, WarningDialog
m = BackupMenu()
texts = [a.text() for a in m.menu().actions() if a.text()]
check("the menu: Export/Backup, Import, Deploy package", texts == ["Export/Backup…", "Import…", "Deploy package…"], texts)
dlg = WarningDialog(None, "backup", 3 * 1_048_576)
from PySide6.QtWidgets import QLabel
label = dlg.findChildren(QLabel)[0].text()
check("the warning text: unencrypted, API keys, Telegram token, CA key",
      all(w in label for w in ("unencrypted", "API keys", "Telegram bot token", "CA private key")), label)
check("the Understood button and the images checkbox (on, with size)",
      dlg.ok_btn.text() == "Understood" and dlg.images.isChecked() and "3.0 MB" in dlg.images.text())

shown = []; m.show_message = lambda ok, text: shown.append((ok, text))
asked = []
m.ask_warning = lambda what: (asked.append(what), (False, True))[1]
m.ask_save_path = lambda title, name: str(tmp / "never.zip")
m.export_action.trigger()
check("Cancel in the warning: nothing written", asked == ["backup"] and not (tmp / "never.zip").exists())
m.ask_warning = lambda what: (True, False)
m.ask_save_path = lambda title, name: (asked.append(name), str(tmp / "menu" / "b.zip"))[1]
m.export_action.trigger(); wait(lambda: not m.work.busy)
check("the default name has a date", asked[-1].startswith("SaiHarness-backup-") and asked[-1].endswith(".zip"), asked[-1])
check("export from the menu writes the backup, images off as chosen",
      (tmp / "menu" / "b.zip").exists() and not any(n.startswith("data/images") for n in zipfile.ZipFile(tmp / "menu" / "b.zip").namelist()))
check("a success message is shown", shown and shown[-1][0] and "Backup written" in shown[-1][1], shown)
m.ask_warning = lambda what: (asked.append(what), (True, True))[1]
m.ask_save_path = lambda title, name: str(tmp / "menu" / "p.zip")
m.deploy_action.trigger(); wait(lambda: not m.work.busy, 120)
check("Deploy package warns too and writes the package", asked[-1] == "deploy package" and (tmp / "menu" / "p.zip").exists()
      and "Run.cmd" in shown[-1][1], shown[-1])

# import from the menu
restarts = []; m.restart_requested.connect(lambda: restarts.append(1))
m.ask_open_path = lambda: str(tmp / "bad.zip")
m.import_action.trigger()
check("a bad file: an error, no restart", shown[-1][0] is False and "Import failed" in shown[-1][1] and not restarts, shown[-1])
m.ask_open_path = lambda: str(out); m.confirm_import = lambda man: False
m.import_action.trigger()
check("a declined import changes nothing", not backup.pending_path(data).exists() and not restarts)
m.confirm_import = lambda man: (asked.append(man["counts"]["connections"]), True)[1]
m.import_action.trigger()
check("a confirmed import is staged and asks for a restart", backup.pending_path(data).exists() and restarts == [1])
backup.pending_path(data).unlink()
m.wait_threads()

# ---- the window: the menu in the Context header, the restart ----
from ui.main_window import MainWindow
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False)
bm = w.context.backup_menu
check("the ⋯ button sits in the Context header", bm.text() == "⋯" and bm.parent() is w.context)
started = []; w.start_detached = lambda prog, args, cwd: (started.append((prog, args, cwd)), True)[1]
w.show(); wait(lambda: w.isVisible())
bm.restart_requested.emit()
check("restart starts app.py again and closes the window", started and started[0][1][0].endswith("app.py") and not w.isVisible(), started)
print("ALL OK" if ok_all else "SOME FAILED")
