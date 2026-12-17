"""SaiHarness browser: a full browser in its own window, used by the user and driven by the model.

Usage: pythonw browser_host.py --data <data folder> [--db <app database>]
One window per data folder (a lock file); a second start asks the running window to come forward and exits.
Commands arrive from core.browser.client over 127.0.0.1 (port and token in data/browser/endpoint.json), one JSON
line per connection, and are run one at a time. Profile (cookies, logins, storage) and cache are kept in
data/browser, downloads go to the user's Downloads folder. No address restrictions: it is the user's own browser.
"""
import argparse
import copy
import faulthandler
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

_flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
if os.environ.get("QT_QPA_PLATFORM") == "offscreen" and "--disable-gpu" not in _flags:
    _flags = (_flags + " --disable-gpu").strip()   # tests: no GPU without a real window
os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (_flags + " --disable-logging").strip()

from PySide6.QtCore import QEvent, QEventLoop, QLockFile, QPoint, QPointF, QTimer, QUrl, Qt  # noqa: E402
from PySide6.QtGui import QAction, QIcon, QKeyEvent, QKeySequence, QWheelEvent  # noqa: E402
from PySide6.QtNetwork import QHostAddress, QTcpServer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineScript,  # noqa: E402
                                      QWebEngineUrlRequestInfo, QWebEngineUrlRequestInterceptor)
from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: E402
from PySide6.QtWidgets import (QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow,  # noqa: E402
                               QMenu, QPushButton, QTabWidget, QToolBar, QToolButton, QVBoxLayout, QWidget)

from core.browser import browser_dir, read_auto_allow, write_auto_allow  # noqa: E402
from core.browser import page_js  # noqa: E402
from core.browser.shields import Shields, site_of, upgrade_url  # noqa: E402
from core.browser.client import ENDPOINT_NAME  # noqa: E402

APP_TITLE = "SaiHarness Browser"
HOME = "about:blank"
SEARCH_URL = "https://duckduckgo.com/?q="
AGENT_ACTIVE_SECS = 20        # the banner stays this long after the agent's last command
MAX_SHOT_WIDTH = 1280         # wider screenshots are scaled down (the model's image budget)
KEEP_SHOTS = 60               # older screenshot files are deleted
LOAD_TIMEOUT = 30.0
JS_WORLD = QWebEngineScript.ScriptWorldId.ApplicationWorld  # page scripts cannot see or spoof ours

KEYS = {
    "enter": Qt.Key_Return, "return": Qt.Key_Return, "tab": Qt.Key_Tab, "escape": Qt.Key_Escape, "esc": Qt.Key_Escape,
    "backspace": Qt.Key_Backspace, "delete": Qt.Key_Delete, "del": Qt.Key_Delete, "space": Qt.Key_Space,
    "up": Qt.Key_Up, "arrowup": Qt.Key_Up, "down": Qt.Key_Down, "arrowdown": Qt.Key_Down,
    "left": Qt.Key_Left, "arrowleft": Qt.Key_Left, "right": Qt.Key_Right, "arrowright": Qt.Key_Right,
    "home": Qt.Key_Home, "end": Qt.Key_End, "pageup": Qt.Key_PageUp, "pagedown": Qt.Key_PageDown,
    "insert": Qt.Key_Insert, **{f"f{i}": getattr(Qt, f"Key_F{i}") for i in range(1, 13)},
}
MODIFIERS = {"ctrl": Qt.ControlModifier, "control": Qt.ControlModifier, "shift": Qt.ShiftModifier,
             "alt": Qt.AltModifier, "meta": Qt.MetaModifier, "win": Qt.MetaModifier, "cmd": Qt.MetaModifier}


class CommandError(Exception):
    """A command failed in a way the model can fix (the text goes back to it)."""


def parse_keys(spec: str):
    """"ctrl+a", "Enter", "shift+Tab" -> (Qt key, modifiers)."""
    parts = [p.strip().lower() for p in re.split(r"\s*\+\s*", spec.strip()) if p.strip()]
    if not parts:
        raise CommandError("keys is empty; examples: Enter, Tab, Escape, ctrl+a, PageDown")
    mods = Qt.NoModifier
    for p in parts[:-1]:
        if p not in MODIFIERS:
            raise CommandError(f"unknown modifier \"{p}\"; use ctrl, shift, alt")
        mods |= MODIFIERS[p]
    last = parts[-1]
    if last in KEYS:
        return KEYS[last], mods
    if len(last) == 1 and last.isascii() and last.isalnum():
        return getattr(Qt, f"Key_{last.upper()}"), mods
    raise CommandError(f"unknown key \"{parts[-1]}\"; examples: Enter, Tab, Escape, Backspace, ArrowDown, PageDown, a")


def to_url(text: str) -> QUrl:
    """What was typed in the address bar: an address, or words for the search engine."""
    text = text.strip()
    if not text:
        return QUrl(HOME)
    if re.match(r"^[a-z][a-z0-9+.-]*:", text, re.I) and not re.match(r"^[^/]+:\d+(/|$)", text):
        return QUrl(text)
    if " " not in text and ("." in text or text.startswith("localhost") or re.match(r"^[^/]+:\d+", text)):
        return QUrl("http://" + text if re.match(r"^(localhost|\d+\.\d+\.\d+\.\d+)([:/]|$)", text) else "https://" + text)
    return QUrl(SEARCH_URL + QUrl.toPercentEncoding(text).data().decode())


def cert_site(url: QUrl) -> str:
    """What an allowed invalid certificate is remembered by: host and port (Chrome does the same)."""
    return f"{url.host().lower()}:{url.port(443)}"


class Page(QWebEnginePage):
    """JavaScript dialogs and file pickers do not block the agent: while it is active they are answered at once."""

    def __init__(self, profile, host, parent):
        super().__init__(profile, parent)
        self.host = host
        self.certificateError.connect(self._certificate_error)

    def _certificate_error(self, error):
        """An invalid certificate: Chromium's default is to refuse the page. The user may go on anyway (a device on
        the local network with a self-signed certificate); the agent may not, it is told to ask the user."""
        url = error.url()
        site = cert_site(url)
        host = url.host().lower()
        if self.host.shields_upgraded(host):
            error.rejectCertificate()   # our own https upgrade: View._finished falls back to http
            return
        if error.isOverridable() and site in self.host.cert_allowed:
            error.acceptCertificate()
            return
        if not error.isMainFrame():
            error.rejectCertificate()   # a frame or resource of a page: only the page itself can be allowed
            return
        if error.isOverridable():
            error.defer()               # the load waits until the user answers in the warning bar
        view = self.parent()
        # a copy: the object of the signal may be a temporary, the copy shares the pending decision
        view.cert_error = {"error": copy.copy(error), "site": site, "url": url.toString(),
                           "text": error.description() or error.type().name, "overridable": error.isOverridable()}
        self.host.cert_changed(view)

    def javaScriptAlert(self, origin, msg):
        if self.host.agent_active():
            self.host.note(f"the page showed an alert: {msg[:300]}")
            return
        super().javaScriptAlert(origin, msg)

    def javaScriptConfirm(self, origin, msg):
        if self.host.agent_active():
            self.host.note(f"the page asked to confirm \"{msg[:300]}\": answered OK")
            return True
        return super().javaScriptConfirm(origin, msg)

    def javaScriptPrompt(self, origin, msg, default):
        if self.host.agent_active():
            self.host.note(f"the page asked \"{msg[:300]}\": answered with the default value")
            return True, default
        return super().javaScriptPrompt(origin, msg, default)

    def chooseFiles(self, mode, old, accepted):
        if self.host.agent_active():
            self.host.note("the page opened a file picker; the agent cannot choose files, ask the user to do it")
            return []
        return super().chooseFiles(mode, old, accepted)


class View(QWebEngineView):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.loading = False
        self.progress = 100
        self.cert_error: dict | None = None   # an invalid certificate waiting for the user's answer
        # the Python object must stay referenced: if only C++ holds the page, the overrides above are lost and a
        # JavaScript alert opens a modal box that blocks every command until someone closes it
        self._page = Page(host.profile, host, self)
        self.setPage(self._page)
        self.loadStarted.connect(self._started)
        self.loadProgress.connect(lambda p: setattr(self, "progress", p))
        self.loadFinished.connect(self._finished)

    def _started(self):
        self.loading = True
        if self.cert_error is not None:   # a new navigation: the old question is gone
            self.cert_error = None
            self.host.cert_changed(self)

    def _finished(self, ok):
        self.loading = False
        if self.cert_error is not None and (ok or self.cert_error["overridable"]):
            # loaded, or the deferred navigation was dropped (another address): the question is gone
            self.cert_error = None
            self.host.cert_changed(self)
        url = self.url()
        host = url.host().lower()
        # the https upgrade failed (no https on this site): back to http, and not upgraded again in this run
        if not ok and url.scheme() == "https" and host in self.host.upgraded and host not in self.host.shields.http_only:
            self.host.shields.http_only.add(host)
            url.setScheme("http")
            self.setUrl(url)

    def createWindow(self, kind):  # target=_blank, window.open: a new tab
        background = kind == QWebEnginePage.WebWindowType.WebBrowserBackgroundTab
        return self.host.new_tab(activate=not background)


class ShieldInterceptor(QWebEngineUrlRequestInterceptor):
    """Every request of every page, on Qt's network thread: the GPC header, the https upgrade of a page, blocking
    by the filter lists. Must be fast and must never raise."""

    MAIN_FRAME = QWebEngineUrlRequestInfo.ResourceType.ResourceTypeMainFrame

    def __init__(self, host):
        super().__init__()
        self.host = host

    def interceptRequest(self, info):
        try:
            info.setHttpHeader(b"Sec-GPC", b"1")   # Global Privacy Control: "do not sell or share my data"
            url = info.requestUrl().toString()
            kind = info.resourceType()
            shields = self.host.shields
            if kind == self.MAIN_FRAME:
                shields.page_opened(url)
                better = upgrade_url(url)
                host = info.requestUrl().host().lower()
                if better and host not in shields.http_only and shields.enabled_for(site_of(url)):
                    self.host.upgraded.add(host)
                    info.redirect(QUrl(better))
                return
            if shields.check(url, info.firstPartyUrl().toString(), kind.name.removeprefix("ResourceType")):
                info.block(True)
        except Exception:  # noqa: BLE001 - a broken check must not break loading
            pass


class BrowserWindow(QMainWindow):
    def __init__(self, data_dir: Path, db_path: Path | None):
        super().__init__()
        self.data_dir, self.db_path = data_dir, db_path
        self.dir = browser_dir(data_dir)
        self.shots = self.dir / "shots"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.token = secrets.token_hex(16)
        self.queue: list = []
        self.busy = False
        self.paused = False
        self.last_agent = 0.0
        self.last_action = ""
        self.notes: list[str] = []
        self.downloads: list[str] = []
        self.shot_scale = 1.0   # screenshot pixels per view pixel (screenshots wider than MAX_SHOT_WIDTH are scaled)

        self.profile = QWebEngineProfile("SaiHarness", self)
        self.profile.setPersistentStoragePath(str(self.dir / "profile"))
        self.profile.setCachePath(str(self.dir / "cache"))
        self.profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
        # without "QtWebEngine/x.y" sites treat it as the Chrome it is, not as an unknown browser
        self.profile.setHttpUserAgent(re.sub(r"\s*QtWebEngine/\S+", "", self.profile.httpUserAgent()))
        self.profile.downloadRequested.connect(self._download)

        # shields: filter lists, third-party cookies, GPC, https upgrade (core/browser/shields.py)
        self.shields = Shields(self.dir / "filters", seed_dirs=(ROOT / "offline" / "filters",),
                               log=lambda text: print(text, file=sys.stderr, flush=True))
        self.upgraded: set[str] = set()   # hosts whose page was switched to https by the shields
        self.cert_allowed: set[str] = set()   # "host:port" whose invalid certificate the user accepted (this run)
        self.agent_call = False            # the command being run came from the agent
        self.interceptor = ShieldInterceptor(self)
        self.profile.setUrlRequestInterceptor(self.interceptor)
        self.profile.cookieStore().setCookieFilter(self._cookie_allowed)
        gpc = QWebEngineScript()
        gpc.setName("sai-gpc")
        gpc.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        gpc.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        gpc.setRunsOnSubFrames(True)
        gpc.setSourceCode("try{Object.defineProperty(Navigator.prototype,'globalPrivacyControl',"
                          "{get:()=>true,configurable:true});}catch(e){}")
        self.profile.scripts().insert(gpc)
        self.shields.start()

        self.setWindowTitle(APP_TITLE)
        icon = ROOT / "ui" / "icon.ico"
        if icon.exists():
            self.setWindowIcon(QIcon(str(icon)))
        self._build_ui()
        self._restore_geometry()
        self.new_tab(HOME)

        self.server = QTcpServer(self)
        self.server.newConnection.connect(self._accept)
        if not self.server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0):
            raise SystemExit("cannot listen on 127.0.0.1")
        endpoint = {"port": self.server.serverPort(), "token": self.token, "pid": os.getpid()}
        (self.dir / ENDPOINT_NAME).write_text(json.dumps(endpoint), encoding="utf-8")

        self.banner_timer = QTimer(self, interval=1000, timeout=self._refresh_banner)
        self.banner_timer.start()
        self.allow_timer = QTimer(self, interval=2000, timeout=self._sync_auto_allow)
        self.allow_timer.start()
        self._sync_auto_allow()

    # --- window ---

    def _build_ui(self):
        bar = QToolBar("Navigation")
        bar.setMovable(False)
        self.addToolBar(bar)
        for text, tip, slot, keys in (("◀", "Back (Alt+Left)", lambda: self.view().back(), "Alt+Left"),
                                      ("▶", "Forward (Alt+Right)", lambda: self.view().forward(), "Alt+Right"),
                                      ("⟳", "Reload (F5)", lambda: self.view().reload(), "F5")):
            act = QAction(text, self, toolTip=tip, triggered=slot)
            act.setShortcut(QKeySequence(keys))
            bar.addAction(act)
        self.address = QLineEdit()
        self.address.setPlaceholderText("Address or search")
        self.address.returnPressed.connect(lambda: self.view().setUrl(to_url(self.address.text())))
        bar.addWidget(self.address)
        self.shield_btn = QToolButton(text="🛡", toolTip="Shields: ads and trackers blocked on this site")
        self.shield_btn.setPopupMode(QToolButton.InstantPopup)
        self.shield_menu = QMenu(self)
        self.shield_menu.aboutToShow.connect(self._fill_shield_menu)
        self.shield_btn.setMenu(self.shield_menu)
        bar.addWidget(self.shield_btn)
        self.auto_allow = QCheckBox("Auto Allow")
        self.auto_allow.setToolTip("The agent's browser actions run without asking for confirmation")
        self.auto_allow.toggled.connect(self._auto_allow_toggled)
        self.auto_allow.setEnabled(self.db_path is not None)
        bar.addWidget(self.auto_allow)
        for text, keys, slot in (("New tab", "Ctrl+T", lambda: (self.new_tab(HOME), self.address.setFocus())),
                                 ("Close tab", "Ctrl+W", lambda: self.close_tab(self.tabs.currentIndex())),
                                 ("Address", "Ctrl+L", lambda: (self.address.setFocus(), self.address.selectAll()))):
            act = QAction(text, self, triggered=slot)
            act.setShortcut(QKeySequence(keys))
            self.addAction(act)

        self.banner = QFrame()
        self.banner.setStyleSheet("QFrame{background:#7a1020;} QLabel{color:white;font-weight:bold;} "
                                  "QPushButton{padding:2px 10px;}")
        row = QHBoxLayout(self.banner)
        row.setContentsMargins(8, 3, 8, 3)
        self.banner_label = QLabel()
        self.pause_btn = QPushButton("Pause agent")
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.allow_off_btn = QPushButton("Turn off Auto Allow")
        self.allow_off_btn.clicked.connect(lambda: self.auto_allow.setChecked(False))
        row.addWidget(self.banner_label, 1)
        row.addWidget(self.allow_off_btn)
        row.addWidget(self.pause_btn)
        self.banner.hide()

        # an invalid certificate of the current tab's page: the user decides (Chrome's "Proceed to … (unsafe)")
        self.cert_bar = QFrame()
        self.cert_bar.setStyleSheet("QFrame{background:#8a4b00;} QLabel{color:white;} QPushButton{padding:2px 10px;}")
        row = QHBoxLayout(self.cert_bar)
        row.setContentsMargins(8, 3, 8, 3)
        self.cert_label = QLabel()
        self.cert_label.setWordWrap(True)
        self.cert_go_btn = QPushButton("Proceed (unsafe)")
        self.cert_go_btn.setToolTip("Open the page anyway; the certificate is accepted for this address until the "
                                    "browser is closed")
        self.cert_go_btn.clicked.connect(lambda: self.cert_answer(True))
        self.cert_back_btn = QPushButton("Don't open")
        self.cert_back_btn.clicked.connect(lambda: self.cert_answer(False))
        row.addWidget(self.cert_label, 1)
        row.addWidget(self.cert_go_btn)
        row.addWidget(self.cert_back_btn)
        self.cert_bar.hide()

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(lambda _i: (self._sync_address(), self._refresh_cert_bar()))
        plus = QToolButton(text="+", toolTip="New tab (Ctrl+T)")
        plus.clicked.connect(lambda: (self.new_tab(HOME), self.address.setFocus()))
        self.tabs.setCornerWidget(plus, Qt.TopRightCorner)

        central = QWidget()
        col = QVBoxLayout(central)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        col.addWidget(self.banner)
        col.addWidget(self.cert_bar)
        col.addWidget(self.tabs, 1)
        self.setCentralWidget(central)
        self.statusBar()

    def _geometry_file(self) -> Path:
        return self.dir / "window.json"

    def _restore_geometry(self):
        try:
            g = json.loads(self._geometry_file().read_text(encoding="utf-8"))
            self.setGeometry(int(g["x"]), int(g["y"]), int(g["w"]), int(g["h"]))
            if g.get("max"):
                self.setWindowState(Qt.WindowMaximized)
        except (OSError, ValueError, KeyError, TypeError):
            self.resize(1280, 900)

    def closeEvent(self, event):
        g = self.normalGeometry() if self.isMaximized() else self.geometry()
        try:
            self._geometry_file().write_text(json.dumps({"x": g.x(), "y": g.y(), "w": g.width(), "h": g.height(),
                                                         "max": self.isMaximized()}), encoding="utf-8")
            ep = self.dir / ENDPOINT_NAME
            if ep.exists() and json.loads(ep.read_text(encoding="utf-8")).get("token") == self.token:
                ep.unlink()
        except (OSError, ValueError):
            pass
        self.server.close()
        while self.tabs.count():  # pages must go before the profile, or Chromium complains at exit
            w = self.tabs.widget(0)
            self.tabs.removeTab(0)
            w.page().deleteLater()
            w.deleteLater()
        super().closeEvent(event)

    # --- tabs ---

    def view(self) -> View:
        return self.tabs.currentWidget()

    def new_tab(self, url: str | None = None, activate: bool = True) -> View:
        v = View(self)
        index = self.tabs.addTab(v, "New tab")
        v.titleChanged.connect(lambda t, v=v: self._tab_title(v, t))
        v.urlChanged.connect(lambda _u, v=v: self._sync_address() if v is self.view() else None)
        v.iconChanged.connect(lambda icon, v=v: self.tabs.setTabIcon(self.tabs.indexOf(v), icon))
        if url:
            v.setUrl(QUrl(url))
        if activate:
            self.tabs.setCurrentIndex(index)
        return v

    def close_tab(self, index: int):
        if self.tabs.count() <= 1:
            self.view().setUrl(QUrl(HOME))
            return
        w = self.tabs.widget(index)
        self.tabs.removeTab(index)
        w.page().deleteLater()
        w.deleteLater()

    def _tab_title(self, v: View, title: str):
        i = self.tabs.indexOf(v)
        if i >= 0:
            self.tabs.setTabText(i, (title or "New tab")[:28])
            self.tabs.setTabToolTip(i, title)
        if v is self.view():
            self.setWindowTitle(f"{title} — {APP_TITLE}" if title else APP_TITLE)

    def _sync_address(self):
        v = self.view()
        if v is None:
            return
        url = v.url().toString()
        self.address.setText("" if url == HOME else url)
        self.setWindowTitle(f"{v.title()} — {APP_TITLE}" if v.title() else APP_TITLE)

    # --- invalid certificates ---

    def shields_upgraded(self, host: str) -> bool:
        """The page is on https only because the shields upgraded it: a bad certificate means "go back to http"."""
        return host in self.upgraded and host not in self.shields.http_only

    def cert_changed(self, view: View):
        if view is self.view():
            self._refresh_cert_bar()
        err = view.cert_error
        if err is not None and self.agent_active():
            self.note(self._cert_note(err))

    @staticmethod
    def _cert_note(err: dict) -> str:
        if err["overridable"]:
            return (f"the certificate of {err['url']} is not valid ({err['text']}); the page is not shown. Only the "
                    "user can decide to open it anyway (\"Proceed\" in the browser window): ask the user, do not "
                    "try to get around it")
        return (f"the certificate of {err['url']} is not valid ({err['text']}) and this site does not allow "
                "going on anyway; tell the user")

    def _refresh_cert_bar(self):
        v = self.view()
        err = v.cert_error if v is not None else None
        if err is None:
            self.cert_bar.hide()
            return
        site = err["site"].removesuffix(":443")
        if err["overridable"]:
            self.cert_label.setText(f"⚠ The certificate of {site} is not valid: {err['text']}. Someone may be "
                                    "impersonating the site. Go on only if you know this server (for example a "
                                    "device on your own network).")
            self.cert_go_btn.setText(f"Proceed to {site} (unsafe)")
        else:
            self.cert_label.setText(f"⚠ The certificate of {site} is not valid: {err['text']}. This site does not "
                                    "allow going on (HSTS or a revoked certificate).")
        self.cert_go_btn.setVisible(err["overridable"])
        self.cert_back_btn.setText("Don't open" if err["overridable"] else "Close")
        self.cert_bar.show()

    def cert_answer(self, proceed: bool, view: View | None = None):
        """The user's answer to the current tab's certificate question."""
        v = view or self.view()
        err = v.cert_error if v is not None else None
        if err is None:
            return
        v.cert_error = None
        self._refresh_cert_bar()
        if not err["overridable"]:
            return
        try:
            if proceed:
                self.cert_allowed.add(err["site"])
                err["error"].acceptCertificate()
                self.statusBar().showMessage(f"Invalid certificate accepted for {err['site']} until the browser "
                                             "is closed", 10000)
            else:
                err["error"].rejectCertificate()
        except RuntimeError:   # the navigation is already gone
            pass

    # --- shields ---

    def _cookie_allowed(self, request) -> bool:
        """Third-party cookies are refused (Brave's default) unless the shields are off for the site."""
        try:
            if not request.thirdParty:
                return True
            first = request.firstPartyUrl
            first = first() if callable(first) else first
            return not self.shields.enabled_for(site_of(first.toString()))
        except Exception:  # noqa: BLE001
            return True

    def current_site(self) -> str:
        v = self.view()
        return site_of(v.url().toString()) if v is not None else ""

    def _refresh_shield(self):
        site = self.current_site()
        if not site:
            self.shield_btn.setText("🛡")
            return
        if not self.shields.enabled_for(site):
            self.shield_btn.setText("🛡 off")
        elif self.shields.engine is None:
            self.shield_btn.setText("🛡 …")
        else:
            n = self.shields.blocked.get(site, 0)
            self.shield_btn.setText(f"🛡 {n}" if n else "🛡")

    def _fill_shield_menu(self):
        menu = self.shield_menu
        menu.clear()
        site = self.current_site()
        if site:
            on = self.shields.enabled_for(site)
            toggle = menu.addAction(f"Shields for {site}")
            toggle.setCheckable(True)
            toggle.setChecked(on)
            toggle.triggered.connect(lambda checked, s=site: self.set_shields(s, checked))
            menu.addAction(f"Blocked on this page: {self.shields.blocked.get(site, 0)}").setEnabled(False)
        if self.shields.engine is None:
            menu.addAction(f"Not blocking yet: {self.shields.error or 'loading the lists'}").setEnabled(False)
        else:
            when = time.strftime("%Y-%m-%d", time.localtime(self.shields.updated))
            menu.addAction(f"Filter lists from {when}").setEnabled(False)
        update = menu.addAction("Update filter lists now")
        update.triggered.connect(self._update_lists)
        off = self.shields.settings.get("off_sites", [])
        if off:
            sub = menu.addMenu(f"Shields off on {len(off)} site(s)")
            for s in off:
                sub.addAction(f"Turn on for {s}").triggered.connect(lambda _c=False, s=s: self.set_shields(s, True))

    def set_shields(self, site: str, on: bool):
        self.shields.set_enabled(site, on)
        self.statusBar().showMessage(f"Shields {'on' if on else 'off'} for {site}; reloading", 5000)
        if self.current_site() == site:
            self.view().reload()
        self._refresh_shield()

    def _update_lists(self):
        import threading
        self.statusBar().showMessage("Updating the filter lists…", 5000)
        done = {}
        threading.Thread(target=lambda: done.update(text=self.shields.update()), daemon=True).start()

        def report():
            if "text" in done:
                self.statusBar().showMessage(done["text"].capitalize(), 10000)
            else:
                QTimer.singleShot(500, report)
        QTimer.singleShot(500, report)

    def _download(self, req):
        folder = Path.home() / "Downloads"
        folder.mkdir(exist_ok=True)
        req.setDownloadDirectory(str(folder))
        req.accept()
        path = str(folder / req.downloadFileName())
        self.statusBar().showMessage(f"Downloading {path}…", 8000)

        def done():
            if req.isFinished():
                state = "saved" if req.state() == req.DownloadState.DownloadCompleted else "failed"
                self.downloads.append(f"{path} ({state})")
                self.downloads[:] = self.downloads[-10:]
                self.statusBar().showMessage(f"Download {state}: {path}", 10000)
        req.isFinishedChanged.connect(done)

    # --- agent state ---

    def agent_active(self) -> bool:
        return time.monotonic() - self.last_agent < AGENT_ACTIVE_SECS

    def note(self, text: str):
        self.notes.append(text)
        self.statusBar().showMessage(text, 10000)

    def _toggle_pause(self):
        self.paused = not self.paused
        self._refresh_banner()

    def _auto_allow_toggled(self, on: bool):
        if self.db_path is not None and on != read_auto_allow(self.db_path):
            try:
                write_auto_allow(self.db_path, on)
            except Exception as e:  # noqa: BLE001 - a locked database must not close the browser
                self.statusBar().showMessage(f"Could not save Auto Allow: {e}", 8000)
        self._refresh_banner()

    def _sync_auto_allow(self):
        if self.db_path is None:
            return
        on = read_auto_allow(self.db_path)
        if on != self.auto_allow.isChecked():
            self.auto_allow.blockSignals(True)
            self.auto_allow.setChecked(on)
            self.auto_allow.blockSignals(False)
            self._refresh_banner()

    def _refresh_banner(self):
        self._refresh_shield()
        active = self.agent_active() or self.paused
        auto = self.auto_allow.isChecked()
        if not active:
            self.banner.hide()
            return
        if self.paused:
            text = "⏸ The agent is paused: its browser commands are refused until you resume"
        else:
            text = "🤖 The agent is controlling the browser" + (" · AUTO ALLOW: no confirmations" if auto else "")
            if self.last_action:
                text += f" · {self.last_action}"
        self.banner_label.setText(text)
        self.pause_btn.setText("Resume agent" if self.paused else "Pause agent")
        self.allow_off_btn.setVisible(auto)
        self.banner.show()

    # --- server ---

    def _accept(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            sock.setProperty("buf", b"")
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(sock.deleteLater)

    def _read(self, sock):
        buf = bytes(sock.property("buf") or b"") + bytes(sock.readAll().data())
        sock.setProperty("buf", buf)
        if b"\n" not in buf:
            if len(buf) > 2_000_000:
                sock.abort()
            return
        line = buf.split(b"\n", 1)[0]
        sock.setProperty("buf", b"")
        self.queue.append((sock, line))
        if not self.busy:
            QTimer.singleShot(0, self._next)

    def _next(self):
        if self.busy or not self.queue:
            return
        sock, line = self.queue.pop(0)
        self.busy = True
        try:
            answer = self._dispatch(line)
        finally:
            self.busy = False
        try:
            if sock.state() == sock.SocketState.ConnectedState:
                sock.write((json.dumps(answer, ensure_ascii=False) + "\n").encode("utf-8"))
                sock.flush()
                sock.disconnectFromHost()
        except RuntimeError:
            pass  # the client gave up and the socket is already gone
        if self.queue:
            QTimer.singleShot(0, self._next)

    def _dispatch(self, line: bytes) -> dict:
        try:
            req = json.loads(line.decode("utf-8"))
        except ValueError:
            return {"ok": False, "error": "bad request"}
        if not isinstance(req, dict) or req.get("token") != self.token:
            return {"ok": False, "error": "wrong token"}
        cmd, args = req.get("cmd"), req.get("args") or {}
        handler = getattr(self, f"cmd_{cmd}", None) if isinstance(cmd, str) else None
        if handler is None:
            return {"ok": False, "error": f"unknown command {cmd}"}
        agent = bool(req.get("agent")) and cmd not in ("ping", "show", "status")
        if agent:
            if self.paused:
                return {"ok": False, "error": "the user has paused the agent in the browser window. Stop using the "
                                             "browser and tell the user; continue only when they ask."}
            self.last_agent = time.monotonic()
            if self.isMinimized():
                self.showNormal()
            self._refresh_banner()
        self.notes = []
        self.agent_call = agent
        try:
            result = handler(**args)
        except CommandError as e:
            return {"ok": False, "error": str(e)}
        except TypeError as e:
            return {"ok": False, "error": f"bad arguments for {cmd}: {e}"}
        except Exception as e:  # noqa: BLE001 - one broken command must not close the user's browser
            return {"ok": False, "error": f"{e.__class__.__name__}: {e}"}
        if agent:
            self.last_agent = time.monotonic()
            self._refresh_banner()
        if isinstance(result, dict) and self.notes:
            result["notes"] = list(self.notes)
        return {"ok": True, "result": result}

    # --- waiting helpers (a nested event loop: commands run one at a time) ---

    def _sleep(self, ms: int):
        loop = QEventLoop()
        QTimer.singleShot(int(ms), loop.quit)
        loop.exec()

    def _js(self, script: str, timeout: float = 10.0, view: View | None = None):
        v = view or self.view()
        box: dict = {}
        loop = QEventLoop()

        def done(value):
            box["v"] = value
            loop.quit()
        # objects are passed back as JSON text: PySide's own conversion turns them into an empty string
        v.page().runJavaScript(f"JSON.stringify({script.strip()})", JS_WORLD, done)
        QTimer.singleShot(int(timeout * 1000), loop.quit)
        loop.exec()
        if "v" not in box:
            raise CommandError("the page did not answer (it may be busy); try again or take a screenshot")
        try:
            return json.loads(box["v"]) if isinstance(box["v"], str) and box["v"] else None
        except ValueError:
            return None

    def _wait_page(self, first_ms: int = 400, timeout: float = LOAD_TIMEOUT):
        """After an action: give a navigation time to start, then wait until loading ends and the page settles."""
        self._sleep(first_ms)
        deadline = time.monotonic() + timeout
        while self.view().loading and self.view().cert_error is None and time.monotonic() < deadline:
            self._sleep(100)
        self._sleep(250)

    def _target(self) -> QWidget:
        """The widget that receives input for the page (Chromium's render widget)."""
        v = self.view()
        target = v.focusProxy()
        if target is None:
            self._wait_page(100, 5)
            target = v.focusProxy()
        if target is None:
            raise CommandError("the page is not ready for input yet; wait and try again")
        return target

    def _state(self) -> dict:
        v = self.view()
        state = {"url": v.url().toString(), "title": v.title(), "loading": v.loading,
                 "tab": self.tabs.currentIndex(), "tabs": self.tabs.count()}
        if v.cert_error is not None:
            state["certificate_error"] = v.cert_error["text"]
            note = self._cert_note(v.cert_error)
            if note not in self.notes:
                self.notes.append(note)
        try:
            state.update(self._js(page_js.SCROLL_STATE, 3))
        except CommandError:
            pass
        return state

    def _act(self, text: str):
        self.last_action = text
        self.statusBar().showMessage(f"Agent: {text}", 8000)
        self._refresh_banner()

    # --- commands ---

    def cmd_ping(self):
        return {"pid": os.getpid()}

    def cmd_show(self, url: str = ""):
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()
        if url:
            self.new_tab(to_url(url).toString())
        return {"shown": True}

    def cmd_pause(self, on: bool = True):
        self.paused = bool(on)
        self._refresh_banner()
        return {"paused": self.paused}

    def cmd_quit(self):
        QTimer.singleShot(0, self.close)
        return {"closing": True}

    def cmd_shields(self, site: str = "", on: bool | None = None, wait: float = 0.0):
        """Shield state of a site (the current one by default); on switches it. wait: seconds to wait for the engine."""
        deadline = time.monotonic() + max(0.0, min(float(wait), 60.0))
        while self.shields.engine is None and time.monotonic() < deadline:
            self._sleep(200)
        site = site or self.current_site()
        if on is not None and site:
            self.shields.set_enabled(site, bool(on))
        return {"site": site, "enabled": self.shields.enabled_for(site) if site else True,
                "engine": self.shields.engine is not None, "error": self.shields.error,
                "blocked": self.shields.blocked.get(site, 0), "off_sites": self.shields.settings.get("off_sites", [])}

    def cmd_certificate(self, proceed: bool = False):
        """The user's own answer to the current tab's invalid certificate (the window's buttons; tests). Never the
        agent's: accepting a certificate is the user's decision."""
        if self.agent_call:
            raise CommandError("only the user can accept an invalid certificate, in the browser window")
        v = self.view()
        if v.cert_error is None:
            raise CommandError("the current tab has no certificate question")
        self.cert_answer(bool(proceed), v)
        self._wait_page(300)
        return self._state()

    def cmd_status(self):
        return {**self._state(), "paused": self.paused, "auto_allow": self.auto_allow.isChecked()}

    def cmd_open(self, url: str, new_tab: bool = False):
        target = to_url(url)
        if not target.isValid():
            raise CommandError(f"not an address: {url}")
        self._act(f"open {target.toString()[:80]}")
        if new_tab:
            self.new_tab()
        self.view().setUrl(target)
        self._wait_page(300)
        return self._state()

    def cmd_nav(self, action: str):
        v = self.view()
        actions = {"back": v.back, "forward": v.forward, "reload": v.reload, "stop": v.stop}
        if action not in actions:
            raise CommandError("action is one of: back, forward, reload, stop")
        self._act(action)
        actions[action]()
        self._wait_page(300)
        return self._state()

    def cmd_tabs(self, switch_to: int = -1):
        if switch_to >= 0:
            if switch_to >= self.tabs.count():
                raise CommandError(f"there is no tab {switch_to}; tabs are numbered 0…{self.tabs.count() - 1}")
            self.tabs.setCurrentIndex(switch_to)
            self._act(f"switch to tab {switch_to}")
        tabs = [{"index": i, "title": self.tabs.widget(i).title(), "url": self.tabs.widget(i).url().toString(),
                 "active": i == self.tabs.currentIndex()} for i in range(self.tabs.count())]
        return {"tabs": tabs, "downloads": list(self.downloads)}

    def cmd_read(self):
        self._wait_page(0, 10)
        snap = self._js(page_js.SNAPSHOT)
        if not isinstance(snap, dict):
            raise CommandError("could not read the page")
        snap["loading"] = self.view().loading
        snap["tab"], snap["tabs"] = self.tabs.currentIndex(), self.tabs.count()
        return snap

    def cmd_screenshot(self, marks: bool = True):
        self._wait_page(0, 10)
        v = self.view()
        snap = self._js(page_js.SNAPSHOT)
        visible = [e for e in (snap or {}).get("elements", []) if e.get("in_view")]
        if marks and visible:
            self._js(page_js.marks(visible))
            self._sleep(120)   # let Chromium draw the labels before the grab
        try:
            pix = v.grab()
        finally:
            if marks and visible:
                self._js(page_js.UNMARK)
        w, h = v.width(), v.height()
        if pix.devicePixelRatio() != 1 or pix.width() != w:
            pix = pix.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            pix.setDevicePixelRatio(1)
        self.shot_scale = 1.0
        if pix.width() > MAX_SHOT_WIDTH:
            self.shot_scale = MAX_SHOT_WIDTH / pix.width()
            pix = pix.scaledToWidth(MAX_SHOT_WIDTH, Qt.SmoothTransformation)
        path = self.shots / f"shot-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.png"
        if not pix.save(str(path), "PNG"):
            raise CommandError("could not save the screenshot")
        for old in sorted(self.shots.glob("shot-*.png"))[:-KEEP_SHOTS]:
            try:
                old.unlink()
            except OSError:
                pass
        zoom = v.zoomFactor() or 1.0
        state = self._state()
        state.update({"path": str(path), "width": pix.width(), "height": pix.height(),
                      "marked": [{"ref": e["ref"], "tag": e["tag"], "name": e["name"],
                                  "x": round(e["x"] * zoom * self.shot_scale), "y": round(e["y"] * zoom * self.shot_scale)}
                                 for e in visible] if marks else []})
        return state

    def _click_at(self, x: int, y: int, double: bool = False, button=Qt.LeftButton):
        """x, y in view pixels (CSS pixels times zoom)."""
        target = self._target()
        v = self.view()
        if not (0 <= x < v.width() and 0 <= y < v.height()):
            raise CommandError(f"the point ({x}, {y}) is outside the page area {v.width()}×{v.height()}")
        zoom = v.zoomFactor() or 1.0
        try:
            self._js(page_js.click_dot(round(x / zoom), round(y / zoom)), 2)
        except CommandError:
            pass
        pos = QPoint(int(x), int(y))
        QTest.mouseMove(target, pos)
        self._sleep(60)
        if double:
            QTest.mouseDClick(target, button, Qt.NoModifier, pos)
        else:
            QTest.mouseClick(target, button, Qt.NoModifier, pos)

    def cmd_click(self, ref: int = 0, x: float = -1, y: float = -1, double: bool = False, button: str = "left"):
        buttons = {"left": Qt.LeftButton, "right": Qt.RightButton, "middle": Qt.MiddleButton}
        if button not in buttons:
            raise CommandError("button is left, right or middle")
        v = self.view()
        zoom = v.zoomFactor() or 1.0
        if ref:
            found = self._js(page_js.locate(ref))
            if not found:
                raise CommandError(f"there is no element [{ref}] on the page now (the page changed). "
                                   "Take a new browser_screenshot or browser_read and use the new numbers.")
            self._sleep(150)
            found = self._js(page_js.locate(ref)) or found  # its position after scrolling into view
            vx, vy = found["x"] * zoom, found["y"] * zoom
            what = f"[{ref}] {found['tag']} \"{found['name']}\""
        elif x >= 0 and y >= 0:
            vx, vy = x / self.shot_scale, y / self.shot_scale
            what = f"({int(x)}, {int(y)})"
        else:
            raise CommandError("pass ref (the element number) or x and y (pixels of the last screenshot)")
        self._act(f"{'double-' if double else ''}click {what}")
        self._click_at(int(vx), int(vy), double, buttons[button])
        self._wait_page()
        return {**self._state(), "clicked": what}

    @staticmethod
    def _type_char(target: QWidget, ch: str):
        """One character as a key press with its text. QTest.keyClicks kills the process on non-Latin letters
        (it derives a key code from the character), so the event is built here: Latin letters and digits get their
        key code, anything else (Cyrillic, symbols, emoji) only the text, which is what Chromium inserts."""
        key = ord(ch.upper()) if ch.isascii() and ch.isalnum() else (Qt.Key_Space if ch == " " else 0)
        mods = Qt.ShiftModifier if ch.isascii() and ch.isalpha() and ch.isupper() else Qt.NoModifier
        for kind in (QEvent.KeyPress, QEvent.KeyRelease):
            QApplication.sendEvent(target, QKeyEvent(kind, key, mods, ch))

    def cmd_type(self,text: str, ref: int = 0, clear: bool = False, submit: bool = False):
        if ref:
            self.cmd_click(ref=ref)
        target = self._target()
        shown = text if len(text) <= 40 else text[:40] + "…"
        self._act(f"type \"{shown}\"" + (f" into [{ref}]" if ref else ""))
        if clear:
            QTest.keyClick(target, Qt.Key_A, Qt.ControlModifier)
            QTest.keyClick(target, Qt.Key_Delete)
        for line_no, line in enumerate(text.split("\n")):
            if line_no:
                QTest.keyClick(target, Qt.Key_Return, Qt.ShiftModifier)
            for ch in line:
                self._type_char(target, ch)
        if submit:
            QTest.keyClick(target, Qt.Key_Return)
            self._wait_page()
        else:
            self._sleep(200)
        return {**self._state(), "typed": len(text)}

    def cmd_key(self, keys: str):
        key, mods = parse_keys(keys)
        target = self._target()
        self._act(f"key {keys}")
        QTest.keyClick(target, key, mods)
        self._wait_page()
        return self._state()

    def cmd_scroll(self, direction: str = "down", amount: float = 1.0, ref: int = 0):
        if direction not in ("down", "up", "left", "right"):
            raise CommandError("direction is down, up, left or right")
        target = self._target()
        v = self.view()
        point = QPointF(v.width() / 2, v.height() / 2)
        if ref:
            found = self._js(page_js.locate(ref))
            if not found:
                raise CommandError(f"there is no element [{ref}] on the page now")
            zoom = v.zoomFactor() or 1.0
            point = QPointF(found["x"] * zoom, found["y"] * zoom)
        self._act(f"scroll {direction}")
        size = v.height() if direction in ("down", "up") else v.width()
        notches = max(1, round(max(0.1, min(float(amount), 20.0)) * size * 0.8 / 100))  # one notch ≈ 100 px
        sign = -1 if direction in ("down", "right") else 1
        for _ in range(notches):
            delta = QPoint(0, 120 * sign) if direction in ("down", "up") else QPoint(120 * sign, 0)
            event = QWheelEvent(point, QPointF(target.mapToGlobal(point.toPoint())), QPoint(0, 0), delta,
                                Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
            QApplication.sendEvent(target, event)
        self._sleep(350)
        return self._state()

    def cmd_wait(self, seconds: float = 2.0):
        self._sleep(int(max(0.1, min(float(seconds), 30.0)) * 1000))
        self._wait_page(0)
        return self._state()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--db", default="")
    opts = parser.parse_args()
    data_dir = Path(opts.data).resolve()
    db_path = Path(opts.db).resolve() if opts.db else data_dir / "saiharness.db"
    folder = browser_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    # pythonw has no console: errors and crash traces go to data/browser/host.log
    log = open(folder / "host.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - open for the whole run
    log.write(f"=== start pid={os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    if sys.stderr is None:
        sys.stderr = log
    faulthandler.enable(log)

    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_TITLE)
    lock = QLockFile(str(folder / "host.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(200):
        from core.browser import client
        endpoint = client._endpoint(data_dir)
        if endpoint:  # the window that is already open comes forward (never start another copy from here)
            try:
                client._exchange(endpoint, {"cmd": "show", "args": {}}, 5)
            except (OSError, ValueError):
                pass
        return 0
    window = BrowserWindow(data_dir, db_path if db_path.exists() else None)
    window.show()
    code = app.exec()
    lock.unlock()
    return code


if __name__ == "__main__":
    sys.exit(main())
