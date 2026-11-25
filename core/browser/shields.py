"""Shields of the browser window, as in Brave (no Qt): ad and tracker blocking by filter lists, a per-site switch,
the https upgrade rule. browser_host.py calls it from Qt's network thread, so check() must stay fast (≈5 µs).

The matching engine is Brave's own (adblock-rust, the `adblock` package). Lists live in data/browser/filters and are
refreshed every UPDATE_DAYS in the background; offline/filters (made by scripts/make_offline.ps1) seeds a computer
without internet. The engine is cached serialized (engine.dat) and rebuilt only when a list changes.
"""
import ipaddress
import json
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

LISTS = {  # file name -> address; EasyList: ads, EasyPrivacy: trackers
    "easylist.txt": "https://easylist.to/easylist/easylist.txt",
    "easyprivacy.txt": "https://easylist.to/easylist/easyprivacy.txt",
}
UPDATE_DAYS = 7
ENGINE_FILE = "engine.dat"
SETTINGS_FILE = "shields.json"
MAX_LIST_BYTES = 20_000_000

# Qt resource type (the enum name without "ResourceType") -> the request type of the filter syntax
KINDS = {
    "MainFrame": "document", "SubFrame": "sub_frame", "Stylesheet": "stylesheet", "Script": "script",
    "Image": "image", "Favicon": "image", "FontResource": "font", "Media": "media", "Object": "object",
    "PluginResource": "object", "Xhr": "xmlhttprequest", "Json": "xmlhttprequest", "Ping": "ping",
    "CspReport": "csp_report", "WebSocket": "websocket", "Worker": "script", "SharedWorker": "script",
    "ServiceWorker": "script",
}


def site_of(url: str) -> str:
    """The site a switch applies to: the host without "www." ("" for about:, data: and the like)."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _is_local(host: str) -> bool:
    if not host or "." not in host or host == "localhost" or host.endswith((".localhost", ".local", ".lan", ".home", ".internal", ".test")):
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved


def upgrade_url(url: str) -> str | None:
    """https instead of http for a public site (a local or private address is left alone, as in Brave)."""
    parts = urlsplit(url)
    if parts.scheme != "http" or _is_local((parts.hostname or "").lower()):
        return None
    netloc = parts.netloc[:-3] if parts.netloc.endswith(":80") else parts.netloc
    return parts._replace(scheme="https", netloc=netloc).geturl()


class Shields:
    def __init__(self, folder: Path, seed_dirs: tuple[Path, ...] = (), log=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.seed_dirs = tuple(Path(d) for d in seed_dirs)
        self.log = log or (lambda _text: None)
        self.engine = None             # adblock.Engine once loaded; None = nothing is blocked yet
        self.error = ""                # why there is no engine (shown in the shield menu)
        self.updated = 0.0             # time of the newest list
        self.blocked: dict[str, int] = {}   # site -> requests blocked since its page was last opened
        self.http_only: set[str] = set()    # hosts where the https upgrade failed (this run only)
        self._lock = threading.Lock()
        self.settings = self._read_settings()

    # --- per-site switch ---

    def _read_settings(self) -> dict:
        try:
            data = json.loads((self.folder / SETTINGS_FILE).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_settings(self):
        tmp = self.folder / (SETTINGS_FILE + ".tmp")
        tmp.write_text(json.dumps(self.settings, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.folder / SETTINGS_FILE)

    def enabled_for(self, site: str) -> bool:
        return site not in self.settings.get("off_sites", [])

    def set_enabled(self, site: str, on: bool):
        off = set(self.settings.get("off_sites", []))
        (off.discard if on else off.add)(site)
        self.settings["off_sites"] = sorted(off)
        self._save_settings()

    # --- checking requests (Qt's network thread) ---

    def check(self, url: str, first_party: str, qt_kind: str) -> bool:
        """True = block this request. Never raises: a broken check must not break the page."""
        engine = self.engine
        if engine is None:
            return False
        site = site_of(first_party)
        if not site or not self.enabled_for(site):
            return False
        try:
            blocked = engine.check_network_urls(url, first_party, KINDS.get(qt_kind, "other")).matched
        except Exception:  # noqa: BLE001
            return False
        if blocked:
            self.blocked[site] = self.blocked.get(site, 0) + 1
        return blocked

    def page_opened(self, url: str):
        self.blocked[site_of(url)] = 0

    # --- lists and the engine ---

    def _list_paths(self) -> list[Path]:
        return [self.folder / name for name in LISTS]

    def _seed(self):
        """Lists missing here are copied from offline/filters (an isolated computer has no other way to get them)."""
        for path in self._list_paths():
            if path.exists():
                continue
            for d in self.seed_dirs:
                src = d / path.name
                if src.is_file():
                    path.write_bytes(src.read_bytes())
                    break

    def needs_update(self) -> bool:
        paths = self._list_paths()
        return any(not p.exists() or time.time() - p.stat().st_mtime > UPDATE_DAYS * 86400 for p in paths)

    def load(self) -> bool:
        """Loads the cached engine or builds it from the lists that are here; False if there are none."""
        try:
            import adblock
        except ImportError:
            self.error = "the adblock package is not installed (run Run.cmd to install the dependencies)"
            return False
        self._seed()
        paths = [p for p in self._list_paths() if p.exists()]
        if not paths:
            self.error = "no filter lists yet (they are downloaded in the background)"
            return False
        newest = max(p.stat().st_mtime for p in paths)
        cache = self.folder / ENGINE_FILE
        engine = None
        if cache.exists() and cache.stat().st_mtime >= newest:
            try:
                engine = adblock.Engine(adblock.FilterSet())
                engine.deserialize(cache.read_bytes())
            except Exception as e:  # noqa: BLE001 - a damaged cache is rebuilt
                self.log(f"[shields] cache not loaded: {e}")
                engine = None
        if engine is None:
            rules = adblock.FilterSet()
            for p in paths:
                rules.add_filter_list(p.read_text(encoding="utf-8", errors="replace"))
            engine = adblock.Engine(rules, optimize=True)
            try:
                tmp = cache.with_suffix(".tmp")
                tmp.write_bytes(engine.serialize())
                os.replace(tmp, cache)
            except OSError as e:
                self.log(f"[shields] cache not saved: {e}")
        with self._lock:
            self.engine, self.error, self.updated = engine, "", newest
        return True

    def update(self, get=None) -> str:
        """Downloads the lists (all or nothing per list), then reloads the engine. Returns a line for the log."""
        import httpx
        get = get or (lambda url: httpx.get(url, timeout=60, follow_redirects=True))
        changed, failed = 0, []
        for path, url in zip(self._list_paths(), LISTS.values()):
            try:
                r = get(url)
                r.raise_for_status()
                data = r.content
                if len(data) > MAX_LIST_BYTES or b"!" not in data[:2000]:
                    raise ValueError("not a filter list")
            except Exception as e:  # noqa: BLE001 - a failed list keeps its old copy
                failed.append(f"{path.name}: {e.__class__.__name__}")
                continue
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            os.replace(tmp, path)
            changed += 1
        if changed:
            self.load()
        text = f"filter lists updated: {changed} of {len(LISTS)}" + (f"; failed: {', '.join(failed)}" if failed else "")
        self.log(f"[shields] {text}")
        return text

    def start(self):
        """At window start: load what is here at once, update in the background when the lists are old."""
        def run():
            self.load()
            if self.needs_update():
                self.update()
        threading.Thread(target=run, daemon=True, name="shields").start()
