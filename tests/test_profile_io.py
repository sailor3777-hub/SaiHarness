"""Model profile export/import: core.profile_io, the Export Model button (Model tab), Import Model (Model Builder)."""
import json, pathlib, sys, tempfile, time
from PySide6.QtWidgets import QApplication
from core import db, profile_io
from core.memory import DEFAULT_RULES

ok_all = True
def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))

db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(tempfile.mkdtemp()) / "t.db"
tmp = pathlib.Path(tempfile.mkdtemp())

# ---- core ----
db.save_connection("lm", "LM Studio", "http://127.0.0.1:1/v1", "sk-SECRET-KEY")
db.save_profile("Deimos", "lm", "qwen-x", "You are Deimos.\nNon-ASCII: éè — ü", 0.6, 9998, "notes", max_steps=99,
                memory_rules="my rules", agent_description="does things")
p = db.get_profile("Deimos")
path = profile_io.export_file(tmp / "sub" / profile_io.file_name("Deimos"), p, db.get_connection("lm"))
raw = path.read_bytes()
data = json.loads(raw.decode("utf-8"))
check("file name: profile name + suffix", path.name == "Deimos.saiprofile.json", path.name)
check("format and version in the file", data["format"] == profile_io.FORMAT and data["version"] == profile_io.VERSION)
check("the API key is not in the file", b"SECRET" not in raw and "api_key" not in json.dumps(data))
check("connection kind and address for reference", data["connection_info"] == {"kind": "LM Studio", "url": "http://127.0.0.1:1/v1"})
check("UTF-8 without BOM, LF", not raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in raw)
back = profile_io.import_file(path)
fields = ("name", "connection", "base_model", "system_prompt", "temperature", "max_tokens", "max_steps", "memory",
          "memory_rules", "agent_description")
check("round trip keeps every field", all(back[k] == p[k] for k in fields), {k: (back[k], p[k]) for k in fields if back[k] != p[k]})
check("unsafe characters in the name are replaced", profile_io.file_name('a/b:c*?') == "a_b_c_.saiprofile.json"
      and profile_io.file_name("..") == "profile.saiprofile.json", profile_io.file_name('a/b:c*?'))
d = profile_io.to_dict({**dict(p), "memory_rules": ""})
check("default memory rules are exported empty", d["memory_rules"] == "")

def fails(content, word, name):
    f = tmp / "bad.json"
    f.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    try:
        profile_io.import_file(f)
    except profile_io.ProfileFileError as e:
        check(name, word in str(e), str(e)); return
    check(name, False, "no error")

fails("{not json", "JSON", "broken JSON: a clear error")
fails('{"name": "x"}', "not a SaiHarness", "foreign JSON: refused")
fails(json.dumps({**data, "version": 99}), "newer", "a newer format: refused")
fails(json.dumps({**data, "name": "  "}), "no name", "an empty name: refused")
fails(json.dumps({**data, "max_tokens": "big"}), "number", "a text number: refused")
fails(json.dumps({**data, "max_steps": 2.5}), "whole", "a fractional step count: refused")
fails(json.dumps({**data, "system_prompt": 5}), "text", "a non-text prompt: refused")
fails(b"\xff\xfe\x00bad", "UTF-8", "not UTF-8: refused")
try:
    profile_io.import_file(tmp / "missing.json"); check("a missing file: refused", False)
except profile_io.ProfileFileError as e:
    check("a missing file: refused", "not found" in str(e), str(e))
bom = tmp / "bom.json"; bom.write_bytes(b"\xef\xbb\xbf" + raw)
check("a file with BOM (edited in Notepad) is read", profile_io.import_file(bom)["name"] == "Deimos")
minimal = profile_io.from_dict({"format": profile_io.FORMAT, "version": 1, "name": "M"})
check("missing fields get defaults", minimal["max_steps"] == 16 and minimal["temperature"] == 0.7 and minimal["connection"] == "")

# ---- UI ----
app = QApplication([])
def wait(cond, timeout=10.0):
    t = time.time()
    while not cond() and time.time() - t < timeout: app.processEvents(); time.sleep(0.005)
    app.processEvents(); return cond()
from ui.context_panel import ModelBuilder, ModelSelector, PROFILE_DIR_SETTING

sel = ModelSelector(); sel.profile.setCurrentText("Deimos")
check("Export Model button exists and is enabled", sel.export_btn.text() == "Export Model" and sel.export_btn.isEnabled())
out = tmp / "ui" / "deimos.saiprofile.json"; asked = []
sel._ask_export_path = lambda default: (asked.append(default), "")[1]
sel.export_btn.click()
check("cancelled dialog: nothing written", asked == ["Deimos.saiprofile.json"] and not out.exists(), asked)
sel._ask_export_path = lambda default: str(out)
sel.export_btn.click()
check("export from the Model tab writes the file", out.exists() and json.loads(out.read_text("utf-8"))["max_steps"] == 99)
check("the export note names the file", "deimos.saiprofile.json" in sel.io_status.text(), sel.io_status.text())
check("the folder is remembered for the next dialog", db.get_setting(PROFILE_DIR_SETTING) == str(out.parent))

b = ModelBuilder()
check("Import Model sits next to Save, Save is not stretched",
      b.import_btn.text() == "Import Model" and b.import_btn.parent() is b.save_btn.parent())
b.show(); wait(lambda: b.isVisible())
check("Save is about as wide as Import", b.save_btn.width() <= b.import_btn.width() * 2, (b.save_btn.width(), b.import_btn.width()))

# import into a fresh form: everything filled, nothing saved yet
db.delete_profile("Deimos")
b._ask_import_path = lambda: str(out)
b.import_btn.click()
check("import fills every field", b.name.text() == "Deimos" and b.connection.currentText() == "lm"
      and b.base_model.currentText() == "qwen-x" and b.system_prompt.toPlainText() == p["system_prompt"]
      and abs(b.temperature.value() - 0.6) < 1e-9 and b.max_tokens.value() == 9998 and b.max_steps.value() == 99
      and b.memory.toPlainText() == "notes" and b.memory_rules.toPlainText() == "my rules"
      and b.agent_description.text() == "does things")
check("import does not save by itself", db.get_profile("Deimos") is None)
check("the status asks to check and press Save", "Imported: Deimos" in b.status.text() and "Save" in b.status.text(), b.status.text())
b.save_btn.click()
check("Save after import stores the profile", db.get_profile("Deimos")["max_steps"] == 99)

# existing name: a warning about overwriting
b._ask_import_path = lambda: str(out)
b.import_btn.click()
check("an existing name warns about overwriting", "overwrite" in b.status.text(), b.status.text())

# a missing connection: not chosen, with the address from the file
data2 = {**json.loads(out.read_text("utf-8")), "name": "Other", "connection": "Katana",
         "connection_info": {"kind": "LM Studio", "url": "http://10.0.0.5:1234/v1"}, "memory_rules": ""}
f2 = tmp / "other.saiprofile.json"; f2.write_text(json.dumps(data2), "utf-8")
b._ask_import_path = lambda: str(f2)
b.import_btn.click()
check("an unknown connection is not chosen", b.connection.currentIndex() == -1)
check("the note names the missing connection and its address", "Katana" in b.status.text() and "10.0.0.5" in b.status.text(), b.status.text())
check("empty memory rules show the default text", b.memory_rules.toPlainText() == DEFAULT_RULES)

# a broken file: the form is left alone
b.name.setText("keep me"); bad = tmp / "x.json"; bad.write_text("[]", "utf-8")
b._ask_import_path = lambda: str(bad)
b.import_btn.click()
check("a bad file: error in the status, the form is untouched", "Import failed" in b.status.text() and b.name.text() == "keep me", b.status.text())
b._ask_import_path = lambda: ""
b.import_btn.click()
check("cancelled import changes nothing", b.name.text() == "keep me")

b.wait_threads()
print("ALL OK" if ok_all else "SOME FAILED")
