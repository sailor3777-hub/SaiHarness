"""Browser use: browser_host.py window (offscreen) driven through core.browser.client and the browser_* tools.

A local http server gives the pages; the window gets its own data folder next to the temp database.
Usage: python tests/test_browser.py <temp db path>
"""
import http.server
import os
import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core import db  # noqa: E402

ARG = Path(sys.argv[1]).resolve()
DATA = ARG.parent / (ARG.stem + "_data")   # the window's data folder: the database's folder, as in the app
shutil.rmtree(DATA, ignore_errors=True)
DATA.mkdir(parents=True)
db.DB_PATH = DATA / "saiharness.db"
db.connect().close()
os.environ["SAI_DB"] = str(db.DB_PATH)
# shield lists of the test: fresh, so the window does not download the real ones; localhost from 127.0.0.1 is a tracker
FILTERS = DATA / "browser" / "filters"
FILTERS.mkdir(parents=True)
(FILTERS / "easylist.txt").write_text("! test list\n||localhost^$third-party\n", encoding="utf-8")
(FILTERS / "easyprivacy.txt").write_text("! test list\n", encoding="utf-8")

import tools_server as ts  # noqa: E402
from core import images  # noqa: E402
from core.browser import AUTO_ALLOW_KEY, client, read_auto_allow, write_auto_allow  # noqa: E402
from core.browser import text as btext  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


PAGES = {
    "/": """<html><head><title>Start</title></head><body>
<h1>Start page</h1>
<input id="q" placeholder="Search here">
<button id="go" onclick="document.getElementById('out').textContent='You typed: '+document.getElementById('q').value">Go</button>
<p id="out">nothing yet</p>
<a href="/next">Next page</a>
<button onclick="alert('hello from alert')">Alert me</button>
<form action="/result" method="get"><input name="w" id="w" placeholder="Word"></form>
<div style="height:3000px">tall</div><p>Bottom line</p>
</body></html>""",
    "/next": "<html><head><title>Next</title></head><body><p>Second page</p><a href='/' target='_blank'>Home in new tab</a></body></html>",
    "/result": "<html><head><title>Result</title></head><body><p>Result page</p></body></html>",
    "/tracker": "<html><head><title>Tracked?</title></head><body><p id='t'>clean</p>"
                "<script src='http://localhost:%PORT%/track.js'></script></body></html>",
    "/track.js": "document.getElementById('t').textContent = 'tracked';",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        body = PAGES.get(path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        if path == "/result":
            body = body.replace("Result page", "Result page " + self.path.split("?", 1)[-1])
        data = body.replace("%PORT%", str(server.server_address[1])).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript" if path.endswith(".js") else "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_a):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"


def https_server():
    """The same pages over https with a fresh self-signed certificate (like a device on the local network)."""
    import datetime
    import ssl
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "SaiHarness test device")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    pem = DATA / f"cert_{x509.random_serial_number()}.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"https://127.0.0.1:{srv.server_address[1]}"


def find(snap, name):
    return next((e for e in snap["elements"] if name in (e.get("name") or "") or name == e.get("placeholder")), None)


try:
    # --- text formatting without a window ---
    snap = {"url": "https://x.test/", "title": "T", "vh": 800, "sh": 800, "sy": 0, "loading": False, "tab": 0, "tabs": 1,
            "elements": [{"ref": 1, "tag": "a", "name": "Home", "href": "/", "in_view": True},
                         {"ref": 2, "tag": "input", "type": "password", "name": "Password", "value": "(filled)", "in_view": True},
                         {"ref": 3, "tag": "button", "name": "Far", "in_view": False}],
            "text": "x" * 20_000}
    text = btext.read(snap)
    check("read: elements in view listed", "[1] link \"Home\" → /" in text and "[2] input password" in text, text[:400])
    check("read: other elements listed apart", "Elsewhere on the page (1" in text and "[3] button" in text)
    check("read: text truncated with offset hint", "browser_read with offset=" in text and len(text) <= 10_500, len(text))
    check("read: offset past the end", "past the end" in btext.read(snap, 50_000))
    shot_text = btext.screenshot({"path": "C:/x/s.png", "width": 100, "height": 50, "url": "u", "title": "t",
                                  "marked": [{"ref": 4, "name": "Go", "tag": "button"}]})
    check("screenshot text: file line for the loop", images.tool_image_paths(shot_text) == ["C:/x/s.png"], shot_text)
    check("tool_image_paths: none in plain text", images.tool_image_paths("no picture") == [])

    # --- the window ---
    t0 = time.monotonic()
    client.ensure_running(DATA, db.DB_PATH)
    check("window starts and answers", client.is_running(DATA), "not running")
    print(f"     (started in {time.monotonic() - t0:.1f} s)")

    # --- shields ---
    shields = client.call(DATA, "shields", {"wait": 20}, agent=False)
    check("shields: engine loaded from the lists", shields["engine"], shields)
    client.call(DATA, "open", {"url": BASE + "/tracker"})
    text = client.call(DATA, "read")["text"]
    shields = client.call(DATA, "shields", agent=False)
    check("shields: a third-party tracker is blocked", "clean" in text and shields["blocked"] >= 1, (text, shields))
    client.call(DATA, "shields", {"on": False}, agent=False)
    client.call(DATA, "nav", {"action": "reload"})
    text = client.call(DATA, "read")["text"]
    check("shields off for the site: the tracker loads", "tracked" in text, text)
    shields = client.call(DATA, "shields", {"on": True}, agent=False)
    check("shields back on", shields["enabled"] and shields["off_sites"] == [], shields)

    state = client.call(DATA, "open", {"url": BASE + "/"})
    check("open: title", state.get("title") == "Start", state)
    snap = client.call(DATA, "read")
    q, go, nxt = find(snap, "Search here"), find(snap, "Go"), find(snap, "Next page")
    check("read: input, button and link numbered", q and go and nxt, [e.get("name") for e in snap["elements"]][:10])
    check("read: page text", "Start page" in snap.get("text", ""), snap.get("text", "")[:100])

    client.call(DATA, "type", {"text": "hello мир", "ref": q["ref"]})
    client.call(DATA, "click", {"ref": go["ref"]})
    snap = client.call(DATA, "read")
    check("type + click: the page reacted", "You typed: hello мир" in snap["text"], snap["text"][:200])

    state = client.call(DATA, "click", {"ref": nxt["ref"]})
    check("click a link: navigates", state.get("title") == "Next", state)
    state = client.call(DATA, "nav", {"action": "back"})
    check("nav back", state.get("title") == "Start", state)

    shot = client.call(DATA, "screenshot", {"marks": True})
    p = Path(shot["path"])
    check("screenshot: png saved", p.exists() and p.stat().st_size > 1000 and p.read_bytes()[:4] == b"\x89PNG", shot)
    check("screenshot: numbered elements with coordinates", shot["marked"] and all("x" in m for m in shot["marked"]))
    snap = client.call(DATA, "read")
    check("screenshot: the marks are removed again", "__sai_marks" not in str(client.call(DATA, "read")["text"]))

    # click by the coordinates the screenshot reported
    snap = client.call(DATA, "read")
    q = find(snap, "Search here")
    client.call(DATA, "type", {"text": "xy", "ref": q["ref"], "clear": True})
    go_mark = next(m for m in client.call(DATA, "screenshot")["marked"] if m["name"] == "Go")
    client.call(DATA, "click", {"x": go_mark["x"], "y": go_mark["y"]})
    check("click by x, y", "You typed: xy" in client.call(DATA, "read")["text"])

    alert = find(client.call(DATA, "read"), "Alert me")
    state = client.call(DATA, "click", {"ref": alert["ref"]})
    check("alert answered without blocking, reported", any("hello from alert" in n for n in state.get("notes", [])), state)

    w = next(e for e in client.call(DATA, "read")["elements"] if e.get("placeholder") == "Word")
    client.call(DATA, "type", {"text": "kiwi", "ref": w["ref"]})
    state = client.call(DATA, "key", {"keys": "Enter"})
    check("key Enter submits a form", state.get("title") == "Result" and "w=kiwi" in state.get("url", ""), state)
    client.call(DATA, "nav", {"action": "back"})

    before = client.call(DATA, "status")["sy"]
    state = client.call(DATA, "scroll", {"direction": "down", "amount": 1})
    check("scroll down moves the page", state.get("sy", 0) > before, (before, state))

    state = client.call(DATA, "open", {"url": BASE + "/next", "new_tab": True})
    tabs = client.call(DATA, "tabs")
    check("open in a new tab", len(tabs["tabs"]) == 2 and tabs["tabs"][1]["active"], tabs)
    link = find(client.call(DATA, "read"), "Home in new tab")
    client.call(DATA, "click", {"ref": link["ref"]})
    tabs = client.call(DATA, "tabs")
    check("target=_blank opens a tab", len(tabs["tabs"]) == 3, tabs)
    tabs = client.call(DATA, "tabs", {"switch_to": 0})
    check("switch tab", tabs["tabs"][0]["active"], tabs)

    try:
        client.call(DATA, "click", {"ref": 9999})
        check("unknown ref is an error", False, "no error")
    except client.BrowserError as e:
        check("unknown ref is an error", "no element [9999]" in str(e), str(e))
    try:
        client.call(DATA, "key", {"keys": "hyper+q"})
        check("bad key is an error", False)
    except client.BrowserError as e:
        check("bad key is an error", "modifier" in str(e), str(e))

    client.call(DATA, "pause", {"on": True}, agent=False)
    try:
        client.call(DATA, "read")
        check("paused: agent commands refused", False)
    except client.BrowserError as e:
        check("paused: agent commands refused", "paused" in str(e), str(e))
    check("paused: the user's own commands still work", client.call(DATA, "status", agent=False)["paused"])
    client.call(DATA, "pause", {"on": False}, agent=False)

    # Auto Allow lives in the app database, shared with the window's checkbox
    write_auto_allow(db.DB_PATH, True)
    check("auto allow: written and read", read_auto_allow(db.DB_PATH) and db.get_setting(AUTO_ALLOW_KEY) == "1")
    time.sleep(2.5)
    check("auto allow: the window picks it up", client.call(DATA, "status", agent=False)["auto_allow"])
    write_auto_allow(db.DB_PATH, False)
    check("auto allow: off", not read_auto_allow(db.DB_PATH))

    # a second start does not open a second window
    proc = client.launch(DATA, db.DB_PATH)
    proc.wait(30)
    check("second start exits, first one keeps running", proc.returncode == 0 and client.is_running(DATA), proc.returncode)

    # --- the tools ---
    out = ts.browser_open(BASE + "/")
    check("tool browser_open: done + screenshot", out.startswith("Done: open") and images.tool_image_paths(out), out[:300])
    out = ts.browser_read()
    check("tool browser_read", "Elements on screen" in out and "Start page" in out, out[:300])
    ref = next(line for line in out.splitlines() if "\"Go\"" in line).split("]")[0].lstrip("[")
    out = ts.browser_click(ref=int(ref))
    check("tool browser_click names what it clicked", "Done: click [" in out and "\"Go\"" in out, out[:200])
    out = ts.browser_click()
    check("tool browser_click without a target is an error", out.startswith(ts.ERROR_PREFIX), out[:200])
    out = ts.browser_tabs()
    check("tool browser_tabs", "Tabs (* = active" in out, out)
    out = ts.browser_key("ctrl+")
    check("tool browser_key with a bad key is an error", out.startswith(ts.ERROR_PREFIX), out)

    # --- invalid certificate: the page waits for the user's answer; the agent cannot accept it ---
    client.call(DATA, "tabs", {"switch_to": 0})
    bad, BAD = https_server()
    t0 = time.monotonic()
    state = client.call(DATA, "open", {"url": BAD + "/"})
    check("bad certificate: reported at once, not after the load timeout",
          state.get("certificate_error") and time.monotonic() - t0 < 15, (state, time.monotonic() - t0))
    check("bad certificate: the agent is told to ask the user",
          any("Only the user" in n for n in state.get("notes", [])), state.get("notes"))
    try:
        client.call(DATA, "certificate", {"proceed": True})
        check("bad certificate: the agent cannot accept it", False, "accepted")
    except client.BrowserError as e:
        check("bad certificate: the agent cannot accept it", "only the user" in str(e), str(e))
    state = client.call(DATA, "certificate", {"proceed": True}, agent=False)
    check("bad certificate: the user proceeds, the page loads",
          state.get("title") == "Start" and not state.get("certificate_error"), state)
    state = client.call(DATA, "open", {"url": BAD + "/next"})
    check("bad certificate: accepted for the address until the browser closes",
          state.get("title") == "Next" and not state.get("certificate_error"), state)
    bad2, BAD2 = https_server()
    state = client.call(DATA, "open", {"url": BAD2 + "/"})
    check("bad certificate: another port asks again", state.get("certificate_error"), state)
    state = client.call(DATA, "certificate", {"proceed": False}, agent=False)
    check("bad certificate: refused, the page is not shown",
          not state.get("certificate_error") and state.get("title") != "Start", state)
    bad.shutdown()
    bad2.shutdown()
finally:
    try:
        client.call(DATA, "quit", agent=False, timeout=10)
    except client.BrowserError:
        pass
    deadline = time.monotonic() + 15
    while client.is_running(DATA) and time.monotonic() < deadline:
        time.sleep(0.3)
    server.shutdown()
    time.sleep(1.0)
    log = DATA / "browser" / "host.log"
    if failures and log.exists():  # the window's own errors (it has no console)
        lines = [x for x in log.read_text(encoding="utf-8", errors="replace").splitlines() if "gpu_channel" not in x]
        print("host.log:\n" + "\n".join(lines[-40:]))
    if not os.environ.get("SAI_KEEP_BROWSER_DATA"):
        shutil.rmtree(DATA, ignore_errors=True)

print("ALL OK" if failures == 0 else f"{failures} FAILED")
