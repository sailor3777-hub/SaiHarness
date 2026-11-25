"""Browser shields without a window: site keys, the https upgrade rule, per-site switch, blocking by a list,
list updates (fake download), seeding from offline/filters.

Usage: python tests/test_browser_shields.py <temp db path>
"""
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.browser import shields as sh  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


ARG = Path(sys.argv[1]).resolve()
WORK = ARG.parent / (ARG.stem + "_shields")
shutil.rmtree(WORK, ignore_errors=True)
WORK.mkdir(parents=True)

check("site_of drops www", sh.site_of("https://www.Example.com/a") == "example.com")
check("site_of of about:blank is empty", sh.site_of("about:blank") == "")
check("upgrade: public http -> https", sh.upgrade_url("http://example.com/x?y=1") == "https://example.com/x?y=1")
check("upgrade: port 80 dropped", sh.upgrade_url("http://example.com:80/") == "https://example.com/")
check("upgrade: https left alone", sh.upgrade_url("https://example.com/") is None)
for local in ("http://localhost:8080/", "http://127.0.0.1/", "http://192.168.1.10/", "http://nas.local/", "http://router/"):
    check(f"upgrade: local left alone ({local})", sh.upgrade_url(local) is None)
check("Qt kinds map to filter types", sh.KINDS["Script"] == "script" and sh.KINDS["Xhr"] == "xmlhttprequest")

LIST = "! Title: test list\n||tracker.example^\n||ads.example^$third-party\n@@||ads.example/allowed.js\n"
folder = WORK / "filters"
s = sh.Shields(folder)
check("no lists: no engine, a reason", not s.load() and s.engine is None and "no filter lists" in s.error, s.error)
check("no engine: nothing blocked", not s.check("https://tracker.example/t.js", "https://news.test/", "Script"))

(folder / "easylist.txt").write_text(LIST, encoding="utf-8")
check("a list: engine loads", s.load() and s.engine is not None, s.error)
check("cache written", (folder / sh.ENGINE_FILE).exists())
check("blocks a listed tracker", s.check("https://tracker.example/t.js", "https://news.test/", "Script"))
check("counts per site", s.blocked.get("news.test") == 1, s.blocked)
check("lets the site's own script through", not s.check("https://news.test/app.js", "https://news.test/", "Script"))
check("third-party rule: blocked from another site", s.check("https://ads.example/a.js", "https://news.test/", "Script"))
check("third-party rule: allowed on its own site", not s.check("https://ads.example/a.js", "https://ads.example/", "Script"))
check("exception rule", not s.check("https://ads.example/allowed.js", "https://news.test/", "Script"))
s.page_opened("https://www.news.test/other")
check("page_opened resets the counter", s.blocked.get("news.test") == 0)

s.set_enabled("news.test", False)
check("site switched off: not blocked", not s.check("https://tracker.example/t.js", "https://news.test/", "Script"))
s2 = sh.Shields(folder)
check("switch persists", not s2.enabled_for("news.test") and s2.enabled_for("other.test"))
s2.set_enabled("news.test", True)
check("switch back on", sh.Shields(folder).enabled_for("news.test"))

s3 = sh.Shields(folder)
t0 = time.perf_counter()
check("engine from cache", s3.load() and s3.check("https://tracker.example/x", "https://a.test/", "Image"))
print(f"     (cache load {time.perf_counter() - t0:.3f} s)")
n = 20000
t0 = time.perf_counter()
for i in range(n):
    s3.check(f"https://a.test/img/{i}.png", "https://a.test/", "Image")
per = (time.perf_counter() - t0) / n * 1e6
check(f"check is fast ({per:.1f} µs)", per < 200, per)

# updates: a fake download; a broken answer keeps the old copy
class Resp:
    def __init__(self, data, status=200):
        self.content, self.status = data, status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(self.status)


fresh = WORK / "fresh"
s4 = sh.Shields(fresh)
check("missing lists need an update", s4.needs_update())
text = s4.update(get=lambda url: Resp(b"! list\n||newtracker.example^\n"))
check("update downloads every list and loads", "2 of 2" in text and s4.engine is not None, text)
check("updated list blocks", s4.check("https://newtracker.example/x.js", "https://a.test/", "Script"))
check("fresh lists need no update", not s4.needs_update())
old = (fresh / "easylist.txt").read_bytes()
text = s4.update(get=lambda url: Resp(b"<html>captive portal</html>"))
check("a non-list answer keeps the old copy", (fresh / "easylist.txt").read_bytes() == old and "failed" in text, text)
text = s4.update(get=lambda url: Resp(b"", 503))
check("a server error keeps the old copy", (fresh / "easylist.txt").read_bytes() == old and "0 of 2" in text, text)
past = time.time() - (sh.UPDATE_DAYS + 1) * 86400
os.utime(fresh / "easylist.txt", (past, past))
check("old lists need an update", s4.needs_update())

seed = WORK / "offline_filters"
seed.mkdir()
(seed / "easylist.txt").write_text(LIST, encoding="utf-8")
s5 = sh.Shields(WORK / "seeded", seed_dirs=(seed,))
check("seeded from offline/filters", s5.load() and (WORK / "seeded" / "easylist.txt").exists()
      and s5.check("https://tracker.example/t.js", "https://b.test/", "Script"))

shutil.rmtree(WORK, ignore_errors=True)
print("ALL OK" if failures == 0 else f"{failures} FAILED")
