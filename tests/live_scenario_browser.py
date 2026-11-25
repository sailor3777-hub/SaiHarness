"""Live browser use: the whole harness (window, MCP toolbox, router, agent loop) with a real model and a visible
browser window. A local "service center" site answers an RMA lookup; the model has to find the status itself.

Usage: python tests/live_scenario_browser.py <base url of the server, e.g. http://127.0.0.1:1234/v1> <model> [task]
Runs on a temporary database and its own browser profile; only browser tools are enabled, Auto Allow is on.
"""
import http.server
import json
import pathlib
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

from PySide6.QtWidgets import QApplication

from core import db

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = tmp / "live_browser.db"
from core.browser import AUTO_ALLOW_KEY, client  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:1234/v1"
MODEL = sys.argv[2] if len(sys.argv) > 2 else "qwen3.8-35b-a3b-distill"

STYLE = "<style>body{font-family:Segoe UI,Arial;margin:0} nav{background:#123;padding:12px} nav a{color:#fff;margin-right:18px} main{padding:24px} .cookie{position:fixed;bottom:0;left:0;right:0;background:#eee;padding:14px;border-top:1px solid #aaa}</style>"
PAGES = {
    "/": f"""<html><head><title>NovaTech Service Center</title>{STYLE}</head><body>
<nav><a href="/">Home</a><a href="/support">Support</a><a href="/contacts">Contacts</a></nav>
<main><h1>NovaTech Service Center</h1><p>We repair handheld gaming PCs and laptops.</p>
<p>Sent us a device? Check its repair progress in the <b>Support</b> section.</p></main>
<div class="cookie">We use cookies. <button onclick="this.parentElement.remove()">Accept</button></div></body></html>""",
    "/support": f"""<html><head><title>Support</title>{STYLE}</head><body>
<nav><a href="/">Home</a><a href="/support">Support</a><a href="/contacts">Contacts</a></nav>
<main><h1>Support</h1><ul><li><a href="/faq">FAQ</a></li><li><a href="/rma">Repair (RMA) status</a></li>
<li><a href="/drivers">Drivers</a></li></ul></main></body></html>""",
    "/rma": f"""<html><head><title>RMA status</title>{STYLE}</head><body>
<nav><a href="/">Home</a><a href="/support">Support</a><a href="/contacts">Contacts</a></nav>
<main><h1>Check repair status</h1><form action="/rma/result" method="get">
<label>RMA number <input name="rma" placeholder="e.g. RMA-12345"></label>
<label>E-mail <input name="email" placeholder="you@example.com"></label>
<button type="submit">Check status</button></form></main></body></html>""",
    "/faq": f"<html><head><title>FAQ</title>{STYLE}</head><body><main><h1>FAQ</h1><p>Repairs take 2-3 weeks.</p></main></body></html>",
    "/drivers": f"<html><head><title>Drivers</title>{STYLE}</head><body><main><h1>Drivers</h1><p>Nothing here.</p></main></body></html>",
    "/contacts": f"<html><head><title>Contacts</title>{STYLE}</head><body><main><h1>Contacts</h1><p>support@novatech.test</p></main></body></html>",
}
ANSWER = "1Z999AA10123456784"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/rma/result":
            q = parse_qs(u.query)
            rma = (q.get("rma") or [""])[0].strip().upper()
            if rma == "RMA-48213":
                body = (f"<html><head><title>RMA-48213</title>{STYLE}</head><body><main><h1>RMA-48213</h1>"
                        f"<p>Status: <b>Repaired, shipped back on 2026-11-20</b></p><p>Tracking number: {ANSWER}</p>"
                        "</main></body></html>")
            else:
                body = f"<html><head><title>Not found</title>{STYLE}</head><body><main><p>No RMA \"{rma}\" found.</p></main></body></html>"
        else:
            body = PAGES.get(u.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_a):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
SITE = f"http://127.0.0.1:{server.server_address[1]}/"
TASK = sys.argv[3] if len(sys.argv) > 3 else (
    f"Open {SITE} in the browser and find the repair status of my device: RMA number RMA-48213. "
    "Tell me the status and the tracking number.")

app = QApplication([])


def wait(cond, timeout=900.0):
    t = time.time()
    while not cond() and time.time() - t < timeout:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    return cond()


db.set_setting(AUTO_ALLOW_KEY, "1")
w = MainWindow(mcp_config=tmp / "mcp.json")
tp, v, ctx = w.tools_panel, w.chat_view, w.context
wait(lambda: tp.states and not tp.connect_req.busy, 60)
c = ctx.connections
c.name.setText("live")
c.url.setText(URL)
c.save_btn.click()
b = ctx.builder
wait(lambda: not b.models_req.busy, 30)
b.name.setText("browser-agent")
b.base_model.setCurrentText(MODEL)
b.max_tokens.setValue(8000)
b.temperature.setValue(0.6)
b.max_steps.setValue(30)
b.system_prompt.setPlainText("You are a helpful assistant. You control a web browser with the browser tools. "
                             "Work step by step: act, look at the screenshot, act again. Answer briefly.")
b.save_btn.click()
browser_ids = [t.id for t in tp.tools if t.name.startswith("browser_")]
tp.tree.set_checked(browser_ids)
tp.enabled = set(browser_ids)
tp._on_tree_toggled()
print(f"model: {MODEL} @ {URL}; tools: {sorted(t.name for t in tp.enabled_tools())}")
print(f"task: {TASK}")

t0 = time.time()
v.input.setPlainText(TASK)
v.send_btn.click()
done = wait(lambda: w.stream is None)
rows = db.list_messages(w.chat_id)
calls = 0
for r in rows:
    if r["role"] == "assistant" and r["tool_calls"]:
        for call in json.loads(r["tool_calls"]):
            calls += 1
            print("   ▸", call["function"]["arguments"][:200])
    elif r["role"] == "tool":
        print("   ◂", r["content"][:160].replace("\n", " | "))
    elif r["role"] == "assistant":
        print("   answer:", r["content"][:600].replace("\n", " "))
answer = rows[-1]["content"] if rows and rows[-1]["role"] == "assistant" else ""
print(f"\n{time.time() - t0:.0f} s, {calls} tool calls, finished: {done}, status: {v.status.text()}")
ok = ANSWER in answer if len(sys.argv) <= 3 else bool(answer.strip())
print("OK   the model found the answer" if ok else "FAIL the model did not find the answer")
try:
    client.call(tmp, "quit", agent=False, timeout=10)
except client.BrowserError:
    pass
server.shutdown()
print("ALL OK" if ok else "1 FAILED")
