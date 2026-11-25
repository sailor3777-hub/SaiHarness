"""The installer and launcher: parsing requirements, finding missing packages, creating the environment, the Run.cmd / Install.cmd files."""
import importlib.util, pathlib, subprocess, sys, tempfile
from importlib import metadata

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("bootstrap", ROOT / "scripts" / "bootstrap.py")
bs = importlib.util.module_from_spec(spec); spec.loader.exec_module(bs)

ok_all = True
def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))

tmp = pathlib.Path(tempfile.mkdtemp())

# ---- parsing requirements ----
req = tmp / "r.txt"
req.write_bytes("﻿httpx==0.28.1\r\n# a comment\r\n\r\nMarkdown_It.Py==4.2.0  # a tail\r\nPySide6\r\n-r other.txt\r\nmcp==2.3.0 ; python_version >= '3.11'\r\n".encode("utf-8"))
check("requirements: BOM, comments, names are normalized",
      bs.parse_requirements(req) == [("httpx", "0.28.1"), ("markdown-it-py", "4.2.0"), ("pyside6", None), ("mcp", "2.3.0")],
      bs.parse_requirements(req))
real = bs.parse_requirements(ROOT / "requirements.txt")
check("the real requirements.txt is parsed in full", len(real) >= 7 and all(v for _, v in real), real)

# ---- what is missing ----
reqs = [("a", "1.0"), ("b", None), ("c", "2.0"), ("d", "3.0")]
got = bs.missing(reqs, {"a": "1.0", "b": "9", "c": None, "d": "3.1"})
check("missing: no package and a different version, an unpinned version is accepted",
      len(got) == 2 and "c (not installed)" in got and "d (installed 3.1, required 3.0)" in got, got)
check("everything in place: empty", bs.missing(reqs, {"a": "1.0", "b": "1", "c": "2.0", "d": "3.0"}) == [])

# ---- packages PySide6 6.12 split out of Addons, left after going back to 6.11 ----
pin611 = [("pyside6", "6.11.3")]
check("split packages of another PySide6 are stale",
      bs.stale_pyside(pin611, {"pyside6-webengine": "6.12.0.140", "pyside6-pdf": "6.12.0.140"}) == ["pyside6-webengine", "pyside6-pdf"])
check("not installed or matching the pin: not stale",
      bs.stale_pyside(pin611, {"pyside6-webengine": None}) == []
      and bs.stale_pyside([("pyside6", "6.12.0")], {"pyside6-webengine": "6.12.0.140", "pyside6-pdf": "6.12.0"}) == [])
check("PySide6 not pinned: nothing is stale", bs.stale_pyside([("httpx", "0.28.1")], {"pyside6-webengine": "6.12.0.140"}) == [])
real_iv = bs.installed_versions
state = {"pyside6": "6.11.3", "pyside6-webengine": "6.12.0.140", "pyside6-pdf": None}
bs.installed_versions = lambda py, names: {n: state.get(n) for n in names}
try:
    sroot = tmp / "stale"; sroot.mkdir()
    (sroot / "requirements.txt").write_text("PySide6==6.11.3\n", encoding="utf-8")
    (sroot / ".venv" / "Scripts").mkdir(parents=True); bs.venv_python(sroot / ".venv").write_bytes(b"")
    order, slogs = [], []
    def fake_remove(py, names, log):
        order.append(("remove", tuple(names))); state["pyside6-webengine"] = None; return True
    code = bs.prepare(sroot, log=slogs.append, remover=fake_remove, installer=lambda *a: order.append(("install",)) or True)
    check("a stale split package: removed with the PySide6 packages, then everything is installed again",
          code == 0 and order == [("remove", ("pyside6-webengine",) + bs.PYSIDE_CORE), ("install",)]
          and any("left from PySide6 6.12.0.140" in m for m in slogs), (code, order, slogs))
    order.clear(); state["pyside6-webengine"] = "6.12.0.140"
    check("removal failed: code 1, nothing installed",
          bs.prepare(sroot, log=slogs.append, remover=lambda *a: False, installer=lambda *a: order.append(1) or True) == 1 and order == [])
finally:
    bs.installed_versions = real_iv

# ---- the interpreter and versions in the environment ----
check("the current Python is suitable", bs.check_python() == "", bs.check_python())
v = bs.installed_versions(pathlib.Path(sys.executable), ["no-such-package-xyz", "pip"])
check("installed_versions: a missing package gives None", v["no-such-package-xyz"] is None, v)
check("installed_versions: a broken interpreter gives None for all", bs.installed_versions(tmp / "nope.exe", ["pip"]) == {"pip": None})

# ---- prepare on a fresh environment (venv is created offline, pip comes from ensurepip) ----
root = tmp / "proj"; root.mkdir()
logs = []; log = logs.append
(root / "requirements.txt").write_text("pip\n", encoding="utf-8")
check("check_only without .venv: code 1, the environment is not created", bs.prepare(root, check_only=True, log=log) == 1 and not (root / ".venv").exists(), logs)
calls = []
check("first run: the environment is created, packages in place, no installation needed",
      bs.prepare(root, log=log, installer=lambda *a: calls.append(a) or True) == 0 and bs.venv_python(root / ".venv").exists() and calls == [], (logs, calls))
pip_ver = bs.installed_versions(bs.venv_python(root / ".venv"), ["pip"])["pip"]
(root / "requirements.txt").write_text(f"pip=={pip_ver}\nno-such-package-xyz==1.0\n", encoding="utf-8")
logs.clear(); calls.clear()
check("check_only: a missing package gives 1 and installs nothing", bs.prepare(root, check_only=True, log=log, installer=lambda *a: calls.append(a) or True) == 1 and calls == [] and any("no-such-package-xyz" in m for m in logs), (logs, calls))
logs.clear(); calls.clear()
check("a package is missing: the installation is called", bs.prepare(root, log=log, installer=lambda *a: calls.append(a) or True) == 1 and len(calls) == 1, calls)
check("the installation reported success but the package is missing: an honest error", any("Still missing" in m for m in logs), logs)
logs.clear()
check("the installation failed: code 1 and a hint about the internet", bs.prepare(root, log=log, installer=lambda *a: False) == 1 and any("internet" in m for m in logs), logs)

# ---- offline packages (offline\wheels from scripts\make_offline.ps1) ----
check("no offline folder: wheels_dir is None", bs.wheels_dir(root) is None)
(root / "offline" / "wheels").mkdir(parents=True)
check("an empty wheels folder does not count", bs.wheels_dir(root) is None)
(root / "offline" / "wheels" / "x-1.0-py3-none-any.whl").write_bytes(b"")
check("a wheels folder with wheels is found", bs.wheels_dir(root) == root / "offline" / "wheels")
cmd = bs.pip_command(pathlib.Path("py.exe"), root / "requirements.txt", bs.wheels_dir(root))
check("offline: pip gets --no-index and --find-links to the folder",
      "--no-index" in cmd and cmd[cmd.index("--find-links") + 1] == str(root / "offline" / "wheels"), cmd)
check("online: no --no-index", "--no-index" not in bs.pip_command(pathlib.Path("py.exe"), root / "requirements.txt", None))
runs = []
class R:
    def __init__(self, code): self.returncode = code
real_run = bs.subprocess.run
try:
    bs.subprocess.run = lambda cmd, *a, **k: (runs.append(cmd), R(0))[1]
    check("install: the local folder is used first and is enough", bs.install(pathlib.Path("py.exe"), root / "requirements.txt", log) and len(runs) == 1 and "--no-index" in runs[0])
    runs.clear(); results = iter([1, 0])
    bs.subprocess.run = lambda cmd, *a, **k: (runs.append(cmd), R(next(results)))[1]
    check("install: when the local packages do not fit, the internet is tried",
          bs.install(pathlib.Path("py.exe"), root / "requirements.txt", log) and len(runs) == 2 and "--no-index" not in runs[1])
finally:
    bs.subprocess.run = real_run
logs.clear()
(root / "requirements.txt").write_text("no-such-package-xyz==1.0\n", encoding="utf-8")
check("a failed install with an offline folder: the hint names make_offline.ps1",
      bs.prepare(root, log=log, installer=lambda *a: False) == 1 and any("make_offline.ps1" in m for m in logs), logs)

# ---- the path length limit (PySide6 has 175-character paths inside .venv) ----
short, deep = pathlib.Path("C:/SaiHarness"), pathlib.Path("C:/" + "x" * 90)
check("a short folder is fine", bs.path_too_long(short, long_paths=lambda: False) == "")
check("a deep folder without long paths: a reason with the limit and the fix",
      "too long" in bs.path_too_long(deep, long_paths=lambda: False) and "C:\\SaiHarness" in bs.path_too_long(deep, long_paths=lambda: False)
      and "LongPathsEnabled" in bs.path_too_long(deep, long_paths=lambda: False))
check("a deep folder with long paths on is fine", bs.path_too_long(deep, long_paths=lambda: True) == "")
check("78 characters is the largest folder that fits", bs.path_too_long(pathlib.Path("C:/" + "x" * 75), lambda: False) == ""
      and bs.path_too_long(pathlib.Path("C:/" + "x" * 76), lambda: False) != "")
check("long_paths_enabled answers without errors", isinstance(bs.long_paths_enabled(), bool))
real_ptl = bs.path_too_long
try:
    bs.path_too_long = lambda r: "the folder path is too long"
    logs.clear(); calls.clear()
    check("prepare stops before installing into a too deep folder",
          bs.prepare(root, log=log, installer=lambda *a: calls.append(a) or True) == 1 and calls == [] and any("too long" in m for m in logs), logs)
finally:
    bs.path_too_long = real_ptl

(root / "requirements.txt").unlink()
check("no requirements.txt: code 1", bs.prepare(root, log=log) == 1)

# ---- Run.cmd / Install.cmd ----
run, inst = (ROOT / "Run.cmd").read_bytes(), (ROOT / "Install.cmd").read_bytes()
for name, data in (("Run.cmd", run), ("Install.cmd", inst)):
    try: data.decode("ascii"); ascii_ok = True
    except UnicodeDecodeError: ascii_ok = False
    check(f"{name}: ASCII only (cmd mixes up UTF-8 after chcp 65001), CRLF, no control characters",
          ascii_ok and b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n") and not [b for b in data if b < 9])
check("Run.cmd starts bootstrap, takes .venv, then py and python, can install Python",
      b"scripts\\bootstrap.py" in run and b".venv\\Scripts\\python.exe" in run and b":find py -3" in run
      and b'-File "%~dp0scripts\\get_python.ps1"' in run and b"Programs\\Python\\Python314\\python.exe" in run)
getpy = (ROOT / "scripts" / "get_python.ps1").read_bytes()
check("get_python.ps1: ASCII, offline installer first, then winget, else the python.org installer checked by its signature",
      getpy.decode("ascii", errors="replace") == getpy.decode("latin-1") and b"winget install" in getpy
      and b"https://www.python.org/ftp/python/" in getpy and b"Get-AuthenticodeSignature" in getpy
      and b"O=Python Software Foundation" in getpy
      and getpy.index(b"offline\\python") < getpy.index(b"winget install") < getpy.index(b"https://www.python.org/ftp/python/"))
mkoff = (ROOT / "scripts" / "make_offline.ps1").read_bytes()
check("make_offline.ps1: ASCII, wheels for 3.11-3.14 on win_amd64, the Python installer checked by its signature",
      mkoff.decode("ascii", errors="replace") == mkoff.decode("latin-1") and b"pip download" in mkoff
      and b"--only-binary=:all:" in mkoff and b"win_amd64" in mkoff and b"'3.11'" in mkoff and b"'3.14'" in mkoff
      and b"offline\\wheels" in mkoff and b"O=Python Software Foundation" in mkoff)
check("Install.cmd calls Run.cmd with --no-launch by full path (cmd may not search the current folder)", b'call "%~dp0Run.cmd" --no-launch' in inst)
help_text = subprocess.run([sys.executable, str(ROOT / "scripts" / "bootstrap.py"), "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
check("bootstrap.py --help works", "--check" in help_text and "--no-launch" in help_text, help_text)

print("ALL OK" if ok_all else "SOME FAILED")
