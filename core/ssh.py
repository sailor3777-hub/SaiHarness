"""SSH sessions for the ssh_* tools (no Qt; paramiko).

The model knows hosts, never secrets. Hosts are saved on the SSH tab (table ``ssh_hosts`` in the main database);
a password is stored encrypted with Windows DPAPI (only this Windows user on this computer can decrypt it).
The main app runs ``gate`` before every ssh_connect: it fetches the server's host key, compares it with
``data/ssh/known_hosts`` (a changed key is refused) and, when the user has to confirm a new key or type a password,
asks in its own window. A password typed there without "Save" goes to the MCP server through ``ssh_pending``
(encrypted, taken once) and then lives only in the server's memory.

``Manager`` lives in the tools_server process: one SSH connection per session, kept open (keepalive) while the
app runs and reconnected by itself when it drops. Every command is its own exec channel on that connection:
clean output and an exit code for the model, a command that waits for input cannot hang the session. The current
folder is remembered by the harness (the command runs after ``cd`` into it, the new $PWD is read back), so ``cd``
works across calls; variables do not survive. ``sudo`` gets the password through SUDO_ASKPASS from the command's
stdin, never through the command line. Commands are ``SshJob``s with the interface of ``core.shell.Job``: a command
that runs longer than WAIT stays in the background (ssh_output / ssh_stop).
"""
import base64
import codecs
import ctypes
import hashlib
import itertools
import os
import posixpath
import re
import shlex
import socket
import sqlite3
import stat
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import paramiko

from core import shell
from core.markers import ERROR_PREFIX

PORT = 22
CONNECT_TIMEOUT = 15.0
CHANNEL_TIMEOUT = 15.0
KEEPALIVE = 30                 # seconds between keepalive packets: a router or NAT does not drop an idle session
WAIT = float(os.environ.get("SAI_SSH_WAIT") or shell.WAIT)  # ssh_run waits this long, then leaves the command running
MAX_LIFETIME = shell.MAX_LIFETIME
KEEP_JOBS = shell.KEEP_JOBS
CHUNK_CHARS = shell.CHUNK_CHARS
READ_MAX_BYTES = 5_000_000     # ssh_read reads at most this much of a remote file
LIST_MAX = 300
PENDING_TTL = 600.0            # a password typed in the window waits this long for the MCP server to take it
PID_MARK = "__SAI_PID__"
CWD_MARK = "__SAI_CWD__"
AUTH_KINDS = {"key": "SSH key / agent", "password": "Password"}
HINT_CONNECT = "connect with ssh_connect first"

SCHEMA = """
CREATE TABLE IF NOT EXISTS ssh_hosts (
    name TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 22,
    user TEXT NOT NULL DEFAULT '',
    auth TEXT NOT NULL DEFAULT 'key',        -- key: SSH keys / agent (key_path or ~/.ssh); password
    key_path TEXT NOT NULL DEFAULT '',
    secret TEXT NOT NULL DEFAULT ''          -- DPAPI-encrypted password (base64): login, key passphrase, sudo
);
CREATE TABLE IF NOT EXISTS ssh_pending (
    target TEXT PRIMARY KEY,                 -- user@host:port
    secret TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ssh_sessions (    -- open sessions of the MCP server, for the SSH tab and gate
    name TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    since TEXT NOT NULL,
    cwd TEXT NOT NULL DEFAULT '',
    running INTEGER NOT NULL DEFAULT 0
);
"""


# --- DPAPI -------------------------------------------------------------------------------------------------------

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(protect: bool, data: bytes) -> bytes:
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_wchar_p, ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_uint32, ctypes.POINTER(_Blob)]
    fn.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in, blob_out = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), _Blob()
    if not fn(ctypes.byref(blob_in), "SaiHarness SSH" if protect else None, None, None, None, 1, ctypes.byref(blob_out)):
        raise OSError(f"DPAPI failed (error {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def protect(text: str) -> str:
    """Encrypts a secret for this Windows user; base64 text for the database. Empty stays empty."""
    return base64.b64encode(_dpapi(True, text.encode("utf-8"))).decode("ascii") if text else ""


def unprotect(blob: str) -> str:
    """The secret, or "" when there is none or it cannot be decrypted (another user or computer, after a restore)."""
    if not blob:
        return ""
    try:
        return _dpapi(False, base64.b64decode(blob)).decode("utf-8")
    except (OSError, ValueError):
        return ""


# --- saved hosts ---------------------------------------------------------------------------------------------------

@dataclass
class Target:
    host: str
    port: int = PORT
    user: str = ""
    name: str = ""        # the saved host's name; "" for an address the model gave
    auth: str = "key"
    key_path: str = ""
    secret: str = ""      # encrypted stored password

    @property
    def key(self) -> str:
        return f"{self.user}@{self.host}:{self.port}"

    @property
    def address(self) -> str:
        return f"{self.user}@{self.host}" + (f":{self.port}" if self.port != PORT else "")

    @property
    def session_name(self) -> str:
        return self.name or self.address


def _row_target(row) -> Target:
    return Target(host=row["host"], port=int(row["port"] or PORT), user=row["user"], name=row["name"],
                  auth=row["auth"] if row["auth"] in AUTH_KINDS else "key", key_path=row["key_path"],
                  secret=row["secret"])


class Store:
    """The ssh_* tables of the main database (used by both the app and the MCP server)."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)

    def _conn(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        con.executescript(SCHEMA)
        return con

    def hosts(self) -> list[Target]:
        with closing(self._conn()) as con:
            return [_row_target(r) for r in con.execute("SELECT * FROM ssh_hosts ORDER BY name COLLATE NOCASE")]

    def get(self, name: str) -> Target | None:
        wanted = (name or "").strip().casefold()
        return next((t for t in self.hosts() if t.name.casefold() == wanted), None) if wanted else None

    def find(self, host: str, port: int, user: str = "") -> Target | None:
        """A saved host with this address (and user, when given)."""
        found = [t for t in self.hosts() if t.host.casefold() == host.casefold() and t.port == port
                 and (not user or t.user == user)]
        return found[0] if len(found) == 1 or (found and user) else None

    def save(self, name: str, host: str, port: int, user: str, auth: str, key_path: str = "",
             password: str | None = None, old_name: str | None = None):
        """password None keeps the stored one, "" removes it."""
        old = self.get(old_name or name)
        secret = old.secret if (old and password is None) else protect(password or "")
        with closing(self._conn()) as con:
            if old is not None:
                con.execute("DELETE FROM ssh_hosts WHERE name = ?", (old.name,))
            con.execute("INSERT OR REPLACE INTO ssh_hosts (name, host, port, user, auth, key_path, secret) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", (name.strip(), host.strip(), int(port or PORT), user.strip(),
                                                          auth if auth in AUTH_KINDS else "key", key_path.strip(), secret))
            con.commit()

    def set_password(self, name: str, password: str):
        with closing(self._conn()) as con:
            con.execute("UPDATE ssh_hosts SET secret = ? WHERE name = ?", (protect(password), name))
            con.commit()

    def delete(self, name: str):
        with closing(self._conn()) as con:
            con.execute("DELETE FROM ssh_hosts WHERE name = ?", (name,))
            con.commit()

    def put_pending(self, target_key: str, password: str):
        with closing(self._conn()) as con:
            con.execute("INSERT OR REPLACE INTO ssh_pending (target, secret, created) VALUES (?, ?, ?)",
                        (target_key, protect(password), time.time()))
            con.commit()

    def take_pending(self, target_key: str) -> str:
        """The password typed in the window for this target (once), "" when there is none."""
        with closing(self._conn()) as con:
            con.execute("DELETE FROM ssh_pending WHERE created < ?", (time.time() - PENDING_TTL,))
            row = con.execute("SELECT secret FROM ssh_pending WHERE target = ?", (target_key,)).fetchone()
            con.execute("DELETE FROM ssh_pending WHERE target = ?", (target_key,))
            con.commit()
        return unprotect(row["secret"]) if row else ""

    def set_sessions(self, rows: list[tuple]):
        with closing(self._conn()) as con:
            con.execute("DELETE FROM ssh_sessions")
            con.executemany("INSERT INTO ssh_sessions (name, address, since, cwd, running) VALUES (?, ?, ?, ?, ?)", rows)
            con.commit()

    def sessions(self) -> list[sqlite3.Row]:
        with closing(self._conn()) as con:
            return con.execute("SELECT * FROM ssh_sessions ORDER BY name").fetchall()


def parse_address(text: str) -> tuple[str, str, int]:
    """"user@host:port", "host", "[::1]:2222", "ssh://user@host" -> (user, host, port); missing parts are "" / 0."""
    text = (text or "").strip()
    if text.lower().startswith("ssh://"):
        text = text[6:].rstrip("/")
    user = ""
    if "@" in text:
        user, text = text.rsplit("@", 1)
    port = 0
    m = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", text)
    if m:
        return user, m.group(1), int(m.group(2) or 0)
    if text.count(":") == 1:
        host, p = text.split(":")
        if p.isdigit():
            return user, host, int(p)
    return user, text, port


def resolve(store: Store, host: str, user: str = "", port: int = 0) -> Target | str:
    """What ssh_connect(host, user, port) means: a saved host by name or address, or a new address. Error text if
    nothing can be made of it."""
    host, user = (host or "").strip(), (user or "").strip()
    port = int(port or 0)
    if not host:
        return "pass host: the name of a saved host (ssh_hosts lists them) or an address like user@10.0.0.5"
    saved = store.get(host)
    if saved is None:
        a_user, a_host, a_port = parse_address(host)
        user, port = user or a_user, port or a_port or PORT
        saved = store.find(a_host, port, user)
        if saved is None:
            if not user:
                return (f"no user for {a_host}: pass user (the account to log in as), or save the host on the SSH tab")
            return Target(host=a_host, port=port, user=user)
    if (user and user != saved.user) or (port and port != saved.port):  # another account on a saved host
        return Target(host=saved.host, port=port or saved.port, user=user or saved.user)
    return saved


# --- host keys -----------------------------------------------------------------------------------------------------

def fingerprint(key: paramiko.PKey) -> str:
    """As OpenSSH shows it: SHA256:<base64 without padding>."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")


class KnownHosts:
    """data/ssh/known_hosts in the OpenSSH format (only ours: ~/.ssh/known_hosts is not used)."""

    def __init__(self, path):
        self.path = Path(path)

    @staticmethod
    def entry(host: str, port: int) -> str:
        return host if port == PORT else f"[{host}]:{port}"

    def _load(self) -> paramiko.HostKeys:
        keys = paramiko.HostKeys()
        if self.path.exists():
            keys.load(str(self.path))
        return keys

    def key_types(self, host: str, port: int) -> list[str]:
        found = self._load().lookup(self.entry(host, port))
        return list(found.keys()) if found else []

    def status(self, host: str, port: int, key: paramiko.PKey) -> str:
        """known | new | changed."""
        found = self._load().lookup(self.entry(host, port))
        if not found:
            return "new"
        return "known" if found.get(key.get_name()) == key else "changed"

    def add(self, host: str, port: int, key: paramiko.PKey):
        keys = self._load()
        keys.add(self.entry(host, port), key.get_name(), key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        keys.save(str(self.path))

    def forget(self, host: str, port: int) -> bool:
        keys = self._load()
        entry = self.entry(host, port)
        if keys.lookup(entry) is None:
            return False
        kept = paramiko.HostKeys()
        for name, by_type in keys.items():
            if name != entry:
                for kind, key in by_type.items():
                    kept.add(name, kind, key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        kept.save(str(self.path))
        return True


def known_hosts_for(db_path) -> KnownHosts:
    return KnownHosts(Path(db_path).parent / "ssh" / "known_hosts")


def probe(host: str, port: int, known: KnownHosts, timeout: float = CONNECT_TIMEOUT) -> paramiko.PKey:
    """The server's host key (no login). Key types already known for this host are preferred, as SSHClient does,
    so the probe sees the same key the connection will."""
    sock = socket.create_connection((host, port), timeout=timeout)
    transport = paramiko.Transport(sock)
    try:
        prefer = known.key_types(host, port)
        if prefer:
            opts = transport.get_security_options()
            opts.key_types = [k for k in prefer if k in opts.key_types] + [k for k in opts.key_types if k not in prefer]
        transport.start_client(timeout=timeout)
        return transport.get_remote_server_key()
    finally:
        transport.close()


def gate(store: Store, known: KnownHosts, args: dict, ask=None) -> tuple[str, bool, bool]:
    """Runs in the app before ssh_connect: (refusal text, refusal is an error, the user confirmed in the window).

    ask(info) -> {"password": str, "remember": bool} or None (cancelled); ask None: nobody at the window (Telegram,
    the scheduler): then only a saved host with a known key and everything it needs can connect."""
    target = resolve(store, str(args.get("host") or ""), str(args.get("user") or ""), args.get("port") or 0)
    if isinstance(target, str):
        return "", False, False  # the tool itself reports it
    if any(row["name"] == target.session_name for row in store.sessions()):
        return "", False, False  # already connected: the tool says so
    try:
        key = probe(target.host, target.port, known)
    except (OSError, paramiko.SSHException, EOFError) as e:
        return f"cannot reach {target.host}:{target.port} ({_why(e)}). Check the address and that SSH runs there.", True, False
    state = known.status(target.host, target.port, key)
    if state == "changed":
        return (f"the host key of {target.host}:{target.port} has CHANGED since the last connection (the server was "
                "reinstalled, or someone is intercepting the connection). Not connected. Tell the user: if the change "
                "is expected, they can forget the old key on the SSH tab (\"Forget host key\") and connect again.",
                True, False)
    has_password = bool(unprotect(target.secret))
    need_password = target.auth == "password" and not has_password
    if state == "known" and target.name and not need_password:
        return "", False, False
    if ask is None:
        why = "its host key is not confirmed yet" if state == "new" else "it needs a password"
        return (f"cannot connect to {target.address} without the user at the window: {why}. Connect once from the app "
                "window, or save the host with its password on the SSH tab.", True, False)
    answer = ask({"session": target.session_name, "address": target.address, "saved": bool(target.name),
                  "auth": target.auth, "host_key": state, "key_type": key.get_name(),
                  "fingerprint": fingerprint(key), "need_password": need_password, "has_password": has_password})
    if not answer:
        return f"The user cancelled the SSH connection to {target.address}. Do not retry unless asked again.", False, False
    if state == "new":
        known.add(target.host, target.port, key)
    password = answer.get("password") or ""
    if answer.get("remember"):
        store.save(target.session_name if not target.name else target.name, target.host, target.port, target.user,
                   ("password" if password else "key") if not target.name else target.auth, target.key_path,
                   password=password if password else None)
    elif password:
        store.put_pending(target.key, password)
    return "", False, True


def _why(e: BaseException) -> str:
    text = str(e).strip()
    return f"{e.__class__.__name__}: {text}" if text else e.__class__.__name__


# --- one connection ------------------------------------------------------------------------------------------------

class Session:
    def __init__(self, target: Target, password: str, known: KnownHosts):
        self.target, self.password, self.known = target, password, known
        self.name = target.session_name
        self.home = ""
        self.cwd = ""
        self.system = ""
        self.since = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.reconnects = 0
        self.client: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None
        self._lock = threading.RLock()

    def connect(self) -> str:
        """Logs in; "" or the reason it failed (never containing the password)."""
        t = self.target
        client = paramiko.SSHClient()
        if self.known.path.exists():
            client.load_host_keys(str(self.known.path))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        kw = dict(hostname=t.host, port=t.port, username=t.user, timeout=CONNECT_TIMEOUT,
                  banner_timeout=CONNECT_TIMEOUT, auth_timeout=CONNECT_TIMEOUT)
        if t.auth == "password" or (not t.name and self.password):
            if not self.password:
                return f"no password for {t.address}: the user types it in the window that ssh_connect opens"
            kw.update(password=self.password, look_for_keys=False, allow_agent=False)
        else:
            kw.update(key_filename=t.key_path or None, look_for_keys=not t.key_path, allow_agent=True,
                      passphrase=self.password or None)
        try:
            client.connect(**kw)
        except paramiko.BadHostKeyException:
            client.close()
            return (f"the host key of {t.host}:{t.port} has CHANGED; not connected. The user can forget the old key "
                    "on the SSH tab if the change is expected")
        except paramiko.AuthenticationException:
            client.close()
            return f"authentication failed for {t.address} (wrong password or key not accepted)"
        except paramiko.SSHException as e:
            client.close()
            if "No authentication methods available" in str(e):
                return (f"no SSH key for {t.address}: none in ~/.ssh, none in ssh-agent and no key file. Tell the user to "
                        "set Login to Password for this host on the SSH tab (or give a key file)")
            if "known_hosts" in str(e):
                return (f"the host key of {t.host}:{t.port} is not confirmed: connect from the app window, it shows "
                        "the key fingerprint for the user to confirm")
            return f"SSH error with {t.address}: {_why(e)}"
        except (OSError, EOFError) as e:
            client.close()
            return f"cannot connect to {t.host}:{t.port} ({_why(e)})"
        client.get_transport().set_keepalive(KEEPALIVE)
        with self._lock:
            old, self.client, self._sftp = self.client, client, None
        if old is not None:
            old.close()
        if not self.home:
            _, out = self.quick('printf "%s\\n" "$HOME"; uname -srm 2>/dev/null || echo unknown system')
            lines = out.splitlines()
            self.home = lines[0].strip() if lines and lines[0].startswith("/") else "/"
            self.system = lines[1].strip() if len(lines) > 1 else ""
            self.cwd = self.cwd or self.home
        return ""

    def alive(self) -> bool:
        transport = self.client.get_transport() if self.client else None
        return bool(transport and transport.is_active())

    def ensure(self) -> str:
        with self._lock:
            if self.alive():
                return ""
            err = self.connect()
            if not err:
                self.reconnects += 1
            return err

    def drop(self):
        with self._lock:
            if self.client is not None:
                self.client.close()

    def channel(self) -> tuple[paramiko.Channel | None, str]:
        """A new exec channel; reconnects once when the connection turned out to be dead."""
        err = ""
        for _ in range(2):
            err = self.ensure()
            if err:
                return None, err
            try:
                return self.client.get_transport().open_session(timeout=CHANNEL_TIMEOUT), ""
            except (paramiko.SSHException, OSError, EOFError) as e:
                err = _why(e)
                self.drop()
        return None, err

    def sftp(self) -> tuple[paramiko.SFTPClient | None, str]:
        err = ""
        for _ in range(2):
            err = self.ensure()
            if err:
                return None, err
            with self._lock:
                if self._sftp is not None and self._sftp.get_channel() is not None and not self._sftp.get_channel().closed:
                    return self._sftp, ""
                try:
                    self._sftp = self.client.open_sftp()
                    return self._sftp, ""
                except (paramiko.SSHException, OSError, EOFError) as e:
                    err = _why(e)
                    self._sftp = None
                    self.drop()
        return None, f"SFTP is not available on {self.name} ({err})"

    def quick(self, command: str, timeout: float = 15.0) -> tuple[int | None, str]:
        """A short helper command (no wrapper): (exit code, output)."""
        ch, err = self.channel()
        if ch is None:
            return None, err
        try:
            ch.set_combine_stderr(True)
            ch.settimeout(timeout)
            ch.exec_command(command)
            ch.shutdown_write()
            data = b""
            while True:
                part = ch.recv(65536)
                if not part:
                    break
                data += part
            code = ch.recv_exit_status() if ch.status_event.wait(5) else None
            return code, data.decode("utf-8", "replace")
        except (OSError, socket.timeout, paramiko.SSHException) as e:
            return None, _why(e)
        finally:
            ch.close()

    def close(self):
        self.drop()


# --- commands ------------------------------------------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def _clean(text: str) -> tuple[str, str]:
    """Removes ANSI escape codes and turns \\r\\n into \\n; returns (clean text, a cut-off tail kept for the next chunk)."""
    hold = ""
    esc = text.rfind("\x1b")
    if esc != -1 and len(text) - esc < 64 and not _ANSI.match(text, esc):
        text, hold = text[:esc], text[esc:]
    if text.endswith("\r"):
        text, hold = text[:-1], "\r" + hold
    return _ANSI.sub("", text).replace("\r\n", "\n"), hold


def wrap(command: str, folder: str) -> str:
    """The script that runs a command: reports its PID, reads the sudo password from stdin (one line), turns off
    pagers and colors, enters the folder, runs the command and reports the new $PWD and the exit code."""
    q = shlex.quote(folder)
    return "\n".join([
        f"printf '{PID_MARK}%s\\n' \"$$\"",
        "IFS= read -r SAI_SUDO_PW || SAI_SUDO_PW=''",
        "export SAI_SUDO_PW",
        "export DEBIAN_FRONTEND=noninteractive PAGER=cat GIT_PAGER=cat MANPAGER=cat SYSTEMD_PAGER= SYSTEMD_COLORS=0 "
        "NO_COLOR=1 TERM=dumb",
        'if [ -n "$SAI_SUDO_PW" ]; then',
        '  SUDO_ASKPASS="$HOME/.cache/saiharness-askpass"; export SUDO_ASKPASS',
        r"""  (umask 077; mkdir -p "$HOME/.cache" && printf '#!/bin/sh\nprintf "%%s\\n" "$SAI_SUDO_PW"\n' > "$SUDO_ASKPASS" && chmod 700 "$SUDO_ASKPASS")""",
        '  sudo() { command sudo -A "$@"; }',
        "else",
        '  sudo() { command sudo -n "$@"; }',
        "fi",
        f"cd -- {q} 2>/dev/null || printf '[folder %s does not exist; running in %s]\\n' {q} \"$PWD\"",
        command,
        "__sai_rc=$?",
        f"printf '\\n{CWD_MARK}%s\\n' \"$PWD\"",
        "exit $__sai_rc",
    ])


def launcher(script: str) -> str:
    """The exec line: bash when the server has it (models write bash), otherwise sh; whatever the login shell is."""
    pick = 'if command -v bash >/dev/null 2>&1; then exec bash -c "$0"; else exec sh -c "$0"; fi'
    return f"sh -c {shlex.quote(pick)} {shlex.quote(script)}"


def uses_sudo(command: str) -> bool:
    return re.search(r"(^|[\s;&|(`])sudo(\s|$)", command) is not None


class SshJob:
    """One remote command; the fields shell.render needs (id, cwd, lifetime, place, state, snapshot)."""

    def __init__(self, job_id: int, session: Session, command: str, cwd: str, channel: paramiko.Channel,
                 lifetime: float = MAX_LIFETIME):
        self.id, self.session, self.command, self.cwd, self.lifetime = job_id, session, command, cwd, lifetime
        self.state = "running"
        self.code: int | None = None
        self.pid = ""
        self._ch = channel
        self._parts: list[str] = []
        self._len = 0
        self._dropped = False
        self._started = time.monotonic()
        self._ended: float | None = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        threading.Thread(target=self._read, daemon=True, name=f"ssh-read-{job_id}").start()
        threading.Thread(target=self._watch, daemon=True, name=f"ssh-watch-{job_id}").start()

    @property
    def place(self) -> str:
        return f"session {self.session.name}, folder {self.cwd}"

    def _append(self, text: str):
        if not text:
            return
        with self._lock:
            if self._dropped:
                return
            room = shell.MAX_OUTPUT_CHARS - self._len
            if len(text) > room:
                text, self._dropped = text[:max(0, room)], True
            self._parts.append(text)
            self._len += len(text)

    def _read(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        head, hold = "", ""
        in_head = True
        try:
            while True:
                data = self._ch.recv(65536)
                if not data:
                    break
                text = decoder.decode(data)
                if in_head:  # the first line is the PID marker
                    head += text
                    if "\n" not in head and len(head) < 200:
                        continue
                    line, _, text = head.partition("\n")
                    if line.startswith(PID_MARK) and line[len(PID_MARK):].strip().isdigit():
                        self.pid = line[len(PID_MARK):].strip()
                    else:
                        text = head
                    in_head = False
                clean, hold = _clean(hold + text)
                self._append(clean)
        except (OSError, EOFError, socket.timeout, paramiko.SSHException):
            pass
        rest = (head if in_head else "") + hold + decoder.decode(b"", final=True)
        self._append(_ANSI.sub("", rest).replace("\r\n", "\n"))
        code = self._ch.exit_status if self._ch.status_event.wait(5) else None
        with self._lock:
            text = "".join(self._parts)
            cut = text.rfind("\n" + CWD_MARK)
            if cut != -1:
                line = text[cut + 1:].split("\n", 1)[0]
                if self.state == "running":
                    self.session.cwd = line[len(CWD_MARK):] or self.session.cwd
                self._parts, self._len = [text[:cut]], cut
            self.code = code if code is not None and code >= 0 else None
            if self.state == "running":
                self.state = "done"
            self._ended = time.monotonic()
        try:
            self._ch.close()
        except (OSError, EOFError):
            pass
        self._done.set()

    def _watch(self):
        if not self._done.wait(self.lifetime):
            self.stop("timeout")

    def wait(self, timeout: float) -> bool:
        return self._done.wait(timeout)

    def stop(self, state: str = "stopped") -> bool:
        """Kills the command's process group on the server, then closes the channel."""
        with self._lock:
            if self.state != "running":
                return False
            self.state = state
        if self.pid.isdigit():
            pid = self.pid
            self.session.quick(f"pg=$(ps -o pgid= -p {pid} 2>/dev/null | tr -d ' '); "
                               f"[ -n \"$pg\" ] && kill -TERM -- -$pg 2>/dev/null; kill -TERM {pid} 2>/dev/null; "
                               f"sleep 1; [ -n \"$pg\" ] && kill -KILL -- -$pg 2>/dev/null; kill -KILL {pid} 2>/dev/null; true",
                               timeout=10)
        try:
            self._ch.close()
        except (OSError, EOFError):
            pass
        self._done.wait(5)
        return True

    def snapshot(self) -> dict:
        with self._lock:
            text = "".join(self._parts)
            cut = text.rfind("\n" + CWD_MARK)
            if cut != -1:
                text = text[:cut]
            text += shell.DROPPED_NOTE if self._dropped else ""
            end = self._ended if self._ended is not None else time.monotonic()
            return {"state": self.state, "code": self.code, "text": text, "elapsed": end - self._started}


# --- the MCP server's side -----------------------------------------------------------------------------------------

def _err(text: str) -> str:
    return ERROR_PREFIX + text


class Manager:
    """All sessions and commands of the MCP server process."""

    def __init__(self, db_path):
        self.store = Store(db_path)
        self.known = known_hosts_for(db_path)
        self.sessions: dict[str, Session] = {}
        self.jobs: dict[int, SshJob] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        try:
            self.store.set_sessions([])  # rows left by an earlier run
        except sqlite3.Error:
            pass

    def publish(self):
        rows = [(s.name, s.target.address, s.since, s.cwd,
                 sum(1 for j in self.jobs.values() if j.session is s and j.state == "running"))
                for s in self.sessions.values()]
        try:
            self.store.set_sessions(rows)
        except sqlite3.Error:
            pass

    # --- sessions ---

    def connect(self, host: str, user: str = "", port: int = 0) -> str:
        target = resolve(self.store, host, user, port)
        if isinstance(target, str):
            return _err(target)
        name = target.session_name
        existing = self.sessions.get(name)
        if existing is not None and existing.alive():
            return (f"Already connected: session \"{name}\" ({existing.target.address}), folder {existing.cwd}. "
                    f"Run commands with ssh_run (session=\"{name}\").")
        pending = self.store.take_pending(target.key)
        stored = unprotect(target.secret)
        password = pending or stored or (existing.password if existing else "")
        session = Session(target, password, self.known)
        err = session.connect()
        if err:
            if "authentication failed" in err and stored and not pending and target.name and target.auth == "password":
                self.store.set_password(target.name, "")  # a wrong saved password: the window asks next time
                err += "; the saved password was removed, the next ssh_connect asks the user for it"
            return _err(err + ".")
        if existing is not None:
            existing.close()
        self.sessions[name] = session
        self.publish()
        sudo = ("sudo works: the harness gives it the password" if password else
                "sudo works only where no password is needed (none is known for this host)")
        return (f"Connected: session \"{name}\" = {target.address} ({session.system or 'unknown system'}), "
                f"folder {session.cwd}.\nRun commands with ssh_run (session=\"{name}\"); `cd` is remembered between "
                f"calls, variables are not. Read and write files with ssh_read / ssh_write. {sudo}.")

    def pick(self, name: str = "") -> Session | str:
        if not self.sessions:
            return _err(f"no SSH session is open: {HINT_CONNECT}.")
        name = (name or "").strip()
        if not name:
            if len(self.sessions) == 1:
                return next(iter(self.sessions.values()))
            return _err("several SSH sessions are open, pass session: " + ", ".join(self.sessions) + ".")
        found = self.sessions.get(name) or next(
            (s for s in self.sessions.values() if name.casefold() in (s.name.casefold(), s.target.address.casefold(),
                                                                      s.target.host.casefold())), None)
        if found is None:
            return _err(f"no open session \"{name}\". Open: {', '.join(self.sessions)}; or {HINT_CONNECT}.")
        return found

    def close(self, name: str = "") -> str:
        session = self.pick(name)
        if isinstance(session, str):
            return session
        for job in list(self.jobs.values()):
            if job.session is session and job.state == "running":
                job.stop()
        session.close()
        self.sessions.pop(session.name, None)
        self.publish()
        return f"Session \"{session.name}\" ({session.target.address}) is closed."

    def close_all(self):
        for name in list(self.sessions):
            self.close(name)

    def describe(self) -> str:
        """Saved hosts and open sessions (no secrets)."""
        lines = []
        hosts = self.store.hosts()
        if hosts:
            lines.append("Saved hosts (pass the name to ssh_connect):")
            for t in hosts:
                lines.append(f"- {t.name}: {t.address}, login by {AUTH_KINDS[t.auth].lower()}"
                             + (", password saved" if t.secret else ""))
        else:
            lines.append("No saved hosts (the user adds them on the SSH tab); ssh_connect also takes an address.")
        if self.sessions:
            lines.append("Open sessions:")
            for s in self.sessions.values():
                running = [str(j.id) for j in self.jobs.values() if j.session is s and j.state == "running"]
                lines.append(f"- {s.name}: {s.target.address}, folder {s.cwd}, connected since {s.since}"
                             + ("" if s.alive() else " (connection lost, reconnects on the next call)")
                             + (f", running run_id {', '.join(running)}" if running else ""))
        else:
            lines.append("No open sessions.")
        return "\n".join(lines)

    # --- commands ---

    def remote_path(self, session: Session, path: str) -> str:
        path = (path or "").strip()
        if path == "~" or path.startswith("~/"):
            path = (session.home or "/") + path[1:]
        if not path.startswith("/"):
            path = posixpath.join(session.cwd or session.home or "/", path)
        return posixpath.normpath(path).replace("//", "/")

    def run(self, command: str, session: str = "", cwd: str = "") -> str:
        s = self.pick(session)
        if isinstance(s, str):
            return s
        if not (command or "").strip():
            return _err("pass command: the shell command to run (bash).")
        folder = self.remote_path(s, cwd) if (cwd or "").strip() else (s.cwd or s.home or "/")
        reconnects = s.reconnects
        ch, err = s.channel()
        if ch is None:
            return _err(f"the connection to {s.name} is lost and reconnecting failed ({err}). Call ssh_connect again.")
        try:
            ch.set_combine_stderr(True)
            ch.exec_command(launcher(wrap(command, folder)))
            ch.sendall(((s.password if uses_sudo(command) else "") + "\n").encode("utf-8"))
            ch.shutdown_write()
        except (OSError, EOFError, paramiko.SSHException) as e:
            ch.close()
            return _err(f"the command did not start on {s.name} ({_why(e)}).")
        with self._lock:
            job = SshJob(next(self._ids), s, command, folder, ch)
            self.jobs[job.id] = job
            for old in [k for k, j in self.jobs.items() if k <= job.id - KEEP_JOBS and j.state != "running"]:
                del self.jobs[old]
        job.wait(WAIT)
        self.publish()
        note = "[the connection had dropped and was restored]\n" if s.reconnects != reconnects else ""
        return note + shell.render(job, 0, CHUNK_CHARS, tool="ssh_output", stop_tool="ssh_stop")[0]

    def job(self, run_id) -> SshJob | None:
        try:
            return self.jobs.get(int(run_id))
        except (TypeError, ValueError):
            return None

    def output(self, run_id, offset: int = 0) -> str:
        job = self.job(run_id)
        if job is None:
            return _err(f"there is no SSH command with run_id={run_id} (the last {KEEP_JOBS} are kept).")
        text, is_error = shell.render(job, offset, CHUNK_CHARS, tool="ssh_output", stop_tool="ssh_stop")
        if job.state != "running":
            self.publish()
        return _err(text) if is_error else text

    def stop(self, run_id) -> str:
        job = self.job(run_id)
        if job is None:
            return _err(f"there is no SSH command with run_id={run_id} (the last {KEEP_JOBS} are kept).")
        if not job.stop():
            return f"run_id={run_id} is not running ({shell.render(job, 0, 200, stop_tool='ssh_stop')[0].splitlines()[0]})."
        self.publish()
        return f"run_id={run_id} was stopped. Output so far: ssh_output with run_id={run_id}."

    # --- files (SFTP) ---

    def _sftp(self, session: str):
        s = self.pick(session)
        if isinstance(s, str):
            return None, None, s
        sftp, err = s.sftp()
        if sftp is None:
            return None, None, _err(err + ".")
        return s, sftp, ""

    @staticmethod
    def _stat(sftp, path):
        try:
            return sftp.stat(path)
        except FileNotFoundError:
            return None
        except OSError as e:
            if getattr(e, "errno", None) == 2:
                return None
            raise

    def read(self, path: str, session: str = "", offset: int = 0, limit: int = CHUNK_CHARS) -> str:
        from core.files import decode_for_edit
        s, sftp, err = self._sftp(session)
        if err:
            return err
        full = self.remote_path(s, path)
        try:
            st = self._stat(sftp, full)
            if st is None:
                return _err(f"{full} does not exist on {s.name}.")
            if stat.S_ISDIR(st.st_mode):
                entries = sorted(sftp.listdir_attr(full), key=lambda a: (not stat.S_ISDIR(a.st_mode or 0), a.filename))
                lines = [f"Folder {full} on {s.name} ({len(entries)} entries):"]
                for a in entries[:LIST_MAX]:
                    lines.append(a.filename + "/" if stat.S_ISDIR(a.st_mode or 0) else f"{a.filename}  {a.st_size} B")
                if len(entries) > LIST_MAX:
                    lines.append(f"[{len(entries) - LIST_MAX} more not shown: use ssh_run with ls or find]")
                return "\n".join(lines)
            if st.st_size > READ_MAX_BYTES:
                return _err(f"{full} is {st.st_size} bytes, too big to read whole: read parts with ssh_run "
                            "(head, tail, grep, sed -n) or copy it with ssh_download.")
            with sftp.open(full, "rb") as f:
                raw = f.read()
        except PermissionError:
            return _err(f"permission denied reading {full}: read it with ssh_run (sudo cat ...).")
        except (OSError, EOFError, paramiko.SSHException) as e:
            return _err(f"reading {full} failed ({_why(e)}).")
        if b"\0" in raw[:8192]:
            return _err(f"{full} is a binary file: copy it with ssh_download, or inspect it with ssh_run.")
        text, _enc = decode_for_edit(raw)
        if text is None:
            text = raw.decode("utf-8", "replace")
        text = text.replace("\r\n", "\n")
        start = max(0, int(offset or 0))
        if start > len(text):
            return _err(f"offset {start} is past the end of {full} ({len(text)} characters).")
        limit = max(200, min(int(limit or CHUNK_CHARS), CHUNK_CHARS))
        chunk = text[start:start + limit]
        end = start + len(chunk)
        if end < len(text):
            chunk += (f"\n[truncated: characters {start}–{end} of {len(text)}; to continue: ssh_read with "
                      f"path=\"{full}\", offset={end}]")
        return chunk or "(empty file)"

    def _mkdirs(self, sftp, folder: str):
        parts, path = [p for p in folder.split("/") if p], ""
        for part in parts:
            path += "/" + part
            if self._stat(sftp, path) is None:
                sftp.mkdir(path)

    def write(self, path: str, content: str, session: str = "", overwrite: bool = False, append: bool = False) -> str:
        from core.files import decode_for_edit
        from core.textfile import MAX_CHARS, _check_syntax, strip_fence
        s, sftp, err = self._sftp(session)
        if err:
            return err
        if overwrite and append:
            return _err("pass either overwrite=true or append=true, not both.")
        if not isinstance(content, str):
            return _err("content must be a string with the file text.")
        if len(content) > MAX_CHARS:
            return _err(f"the text is too long (over {MAX_CHARS} characters); write it in parts with append=true.")
        full = self.remote_path(s, path)
        if not path.strip() or full == "/":
            return _err("pass path: the remote file to write.")
        if not full.endswith(".md"):
            content = strip_fence(content)
        try:
            st = self._stat(sftp, full)
            if st is not None and stat.S_ISDIR(st.st_mode):
                return _err(f"{full} is a folder.")
            if st is not None and not (overwrite or append):
                return _err(f"{full} already exists; to replace it pass overwrite=true (the old one is kept as .bak), "
                            "to add to its end pass append=true.")
            if append and not content:
                return _err("content is empty, nothing to append.")
            old, newline, enc = b"", "\n", "utf-8"
            if st is not None:
                with sftp.open(full, "rb") as f:
                    old = f.read()
                if old:
                    decoded, found = decode_for_edit(old)
                    if decoded is not None:
                        enc = found
                        newline = "\r\n" if "\r\n" in decoded and "\n" not in decoded.replace("\r\n", "") else "\n"
            body = content.replace("\r\n", "\n").replace("\r", "\n")
            if body and not body.endswith("\n"):
                body += "\n"
            if append and old and not old.endswith((b"\n", b"\r")):
                body = "\n" + body
            data = body.replace("\n", newline).encode(enc)
            if append and enc == "utf-8-sig" and data.startswith(b"\xef\xbb\xbf"):
                data = data[3:]
            folder = posixpath.dirname(full)
            self._mkdirs(sftp, folder)
            tmp = full + ".sai-tmp"
            with sftp.open(tmp, "wb") as f:
                f.write(old + data if append else data)
            if st is not None:
                sftp.chmod(tmp, stat.S_IMODE(st.st_mode))
            backup = ""
            if st is not None and overwrite:
                backup = full + ".bak"
                n = 0
                while self._stat(sftp, backup) is not None:
                    n += 1
                    backup = f"{full}.bak.{n}"
                with sftp.open(backup, "wb") as f:
                    f.write(old)
            sftp.posix_rename(tmp, full)
        except PermissionError:
            return _err(f"permission denied writing {full} on {s.name}. For a file of root: write it to /tmp with "
                        "ssh_write, then ssh_run `sudo cp /tmp/<file> <target>`.")
        except (OSError, EOFError, paramiko.SSHException) as e:
            return _err(f"writing {full} failed ({_why(e)}); the file was not changed.")
        what = "appended to" if append and st is not None else ("replaced" if st is not None else "created")
        lines = body.count("\n")
        msg = f"{full} on {s.name}: {what} ({lines} lines)." + (f" Old version: {backup}." if backup else "")
        warning = _check_syntax(Path(full), (old.decode(enc, "replace") if append else "") + body)
        return msg + (f"\nWarning: {warning}. The file is written; fix it if needed." if warning else "")

    def upload(self, local: Path, remote: str, session: str = "", overwrite: bool = False) -> str:
        s, sftp, err = self._sftp(session)
        if err:
            return err
        full = self.remote_path(s, remote or local.name)
        try:
            st = self._stat(sftp, full)
            if st is not None and stat.S_ISDIR(st.st_mode):
                full = posixpath.join(full, local.name)
                st = self._stat(sftp, full)
            if st is not None and not overwrite:
                return _err(f"{full} already exists on {s.name}; pass overwrite=true to replace it (the old one is "
                            "kept as .bak).")
            self._mkdirs(sftp, posixpath.dirname(full))
            tmp = full + ".sai-tmp"
            sftp.put(str(local), tmp)
            backup = ""
            if st is not None:
                backup = full + ".bak"
                if self._stat(sftp, backup) is not None:
                    sftp.remove(backup)
                sftp.posix_rename(full, backup)
            sftp.posix_rename(tmp, full)
        except PermissionError:
            return _err(f"permission denied writing {full} on {s.name}: upload to /tmp, then ssh_run `sudo cp`.")
        except (OSError, EOFError, paramiko.SSHException) as e:
            return _err(f"uploading to {full} failed ({_why(e)}).")
        return (f"Uploaded {local} → {s.name}:{full} ({local.stat().st_size} bytes)."
                + (f" Old version: {backup}." if backup else ""))

    def download(self, remote: str, local: Path, session: str = "", overwrite: bool = False) -> str:
        s, sftp, err = self._sftp(session)
        if err:
            return err
        full = self.remote_path(s, remote)
        try:
            st = self._stat(sftp, full)
            if st is None:
                return _err(f"{full} does not exist on {s.name}.")
            if stat.S_ISDIR(st.st_mode):
                return _err(f"{full} is a folder: pack it first with ssh_run (tar czf /tmp/x.tgz ...), then download that.")
            if local.is_dir():
                local = local / posixpath.basename(full)
            if local.exists() and not overwrite:
                return _err(f"{local} already exists; pass overwrite=true to replace it (the old one is kept as .bak).")
            local.parent.mkdir(parents=True, exist_ok=True)
            tmp = local.with_name(local.name + ".sai-tmp")
            sftp.get(full, str(tmp))
            backup = ""
            if local.exists():
                backup = str(local.with_name(local.name + ".bak"))
                os.replace(local, backup)
            os.replace(tmp, local)
        except PermissionError:
            return _err(f"permission denied reading {full}: copy it with ssh_run (sudo cp ... /tmp/; sudo chmod) first.")
        except (OSError, EOFError, paramiko.SSHException) as e:
            return _err(f"downloading {full} failed ({_why(e)}).")
        return (f"Downloaded {s.name}:{full} → {local} ({local.stat().st_size} bytes)."
                + (f" Old version: {backup}." if backup else ""))
