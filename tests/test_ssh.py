"""SSH tools (core/ssh.py) against an SSH server inside this test (paramiko, 127.0.0.1): DPAPI, saved hosts, the
gate before ssh_connect (host key, password window), login by password and key, commands (cwd remembered, exit
codes, background, stop, sudo through SUDO_ASKPASS, no stdin), reconnecting, SFTP read/write/upload/download, the
router's before_call, the MCP registration, the connection window and the SSH tab.

The server runs commands through Git Bash (Windows has no POSIX shell); without Git Bash those checks are skipped."""
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.stdout.reconfigure(encoding="utf-8")
os.environ["SAI_SSH_WAIT"] = "3"

import logging  # noqa: E402
import paramiko  # noqa: E402

logging.getLogger("paramiko").setLevel(logging.CRITICAL)  # the server side logs every dropped probe

from core import db  # noqa: E402

db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(tempfile.mkdtemp()) / "t.db"
db.connect().close()

from core import ssh  # noqa: E402
from core.markers import ERROR_PREFIX  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


TMP = pathlib.Path(tempfile.mkdtemp())
HOME = TMP / "home"
HOME.mkdir()
PASSWORD = "s3cret! 'q\"x"
USER = "tester"
BASH = next((p for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe") if os.path.exists(p)), None)
if BASH is None and shutil.which("git"):
    guess = pathlib.Path(shutil.which("git")).resolve().parents[1] / "bin" / "bash.exe"
    BASH = str(guess) if guess.exists() else None


def posix(path: pathlib.Path) -> str:
    s = str(path).replace("\\", "/")
    return f"/{s[0].lower()}{s[2:]}" if re.match(r"^[A-Za-z]:", s) else s


def real(path: str) -> str:
    m = re.match(r"^/([a-zA-Z])(/.*)?$", path)
    return f"{m.group(1).upper()}:{m.group(2) or '/'}" if m else path


# --- a fake sudo for the server's PATH: -A asks SUDO_ASKPASS, -n refuses ---
BIN = TMP / "bin"
BIN.mkdir()
(BIN / "sudo").write_bytes((
    "#!/bin/sh\n"
    "if [ \"$1\" = \"-A\" ]; then shift; pw=$(\"$SUDO_ASKPASS\");\n"
    f"  if [ \"$pw\" = '{PASSWORD.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}' ]; then echo SUDO-OK; exec \"$@\"; fi\n"
    "  echo 'sudo: wrong password'; exit 1; fi\n"
    "if [ \"$1\" = \"-n\" ]; then echo 'sudo: a password is required'; exit 1; fi\n"
    "echo 'sudo: no tty'; exit 1\n").encode())


# --- the test server ---

class StubHandle(paramiko.SFTPHandle):
    def stat(self):
        try:
            return paramiko.SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def chattr(self, attr):
        return paramiko.SFTP_OK


class StubSFTP(paramiko.SFTPServerInterface):
    def canonicalize(self, path):
        return path if path.startswith("/") else posix(HOME) + "/" + path

    def list_folder(self, path):
        try:
            out = []
            for name in os.listdir(real(path)):
                attr = paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(real(path), name)))
                attr.filename = name
                out.append(attr)
            return out
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(real(path)))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    lstat = stat

    def open(self, path, flags, attr):
        flags |= getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(real(path), flags, 0o666)
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        if flags & os.O_WRONLY:
            mode = "ab" if flags & os.O_APPEND else "wb"
        elif flags & os.O_RDWR:
            mode = "a+b" if flags & os.O_APPEND else "r+b"
        else:
            mode = "rb"
        f = os.fdopen(fd, mode)
        h = StubHandle(flags)
        h.filename, h.readfile, h.writefile = real(path), f, f
        return h

    def remove(self, path):
        try:
            os.remove(real(path))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK

    def rename(self, old, new):
        try:
            os.rename(real(old), real(new))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK

    def posix_rename(self, old, new):
        try:
            os.replace(real(old), real(new))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK

    def mkdir(self, path, attr):
        try:
            os.mkdir(real(path))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK

    def chattr(self, path, attr):
        return paramiko.SFTP_OK




def make_client_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    priv = ed25519.Ed25519PrivateKey.generate()
    pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
    path = TMP / "id_test"
    path.write_bytes(pem)
    return path, paramiko.Ed25519Key.from_private_key_file(str(path))


KEY_PATH, CLIENT_KEY = make_client_key()


class Server(paramiko.ServerInterface):
    def __init__(self, owner):
        self.owner = owner

    def get_allowed_auths(self, username):
        return "password,publickey"

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == (USER, PASSWORD) else paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL if username == USER and key == CLIENT_KEY else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        if BASH is None:
            return False
        self.owner.commands.append(command.decode() if isinstance(command, bytes) else command)
        threading.Thread(target=self.owner.execute, args=(channel, command), daemon=True).start()
        return True


class TestServer:
    def __init__(self, host_key=None):
        self.host_key = host_key or paramiko.RSAKey.generate(2048)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(20)
        self.port = self.sock.getsockname()[1]
        self.transports: list[paramiko.Transport] = []
        self.commands: list[str] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            t = paramiko.Transport(conn)
            t.add_server_key(self.host_key)
            t.set_subsystem_handler("sftp", paramiko.SFTPServer, StubSFTP)
            try:
                t.start_server(server=Server(self))
            except (paramiko.SSHException, EOFError, OSError):
                continue
            self.transports.append(t)

    def drop_all(self):
        for t in self.transports:
            t.close()
        self.transports.clear()

    def execute(self, channel, command):
        env = dict(os.environ, HOME=posix(HOME), PATH=posix(BIN) + ":/usr/bin:/bin", MSYS="winsymlinks:native")
        proc = subprocess.Popen([BASH, "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env, cwd=str(HOME),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        def pump_in():
            try:
                while True:
                    data = channel.recv(4096)
                    if not data:
                        break
                    proc.stdin.write(data)
                    proc.stdin.flush()
            except (OSError, EOFError):
                pass
            try:
                proc.stdin.close()
            except OSError:
                pass

        def watch_close():
            while proc.poll() is None:
                if channel.closed:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                    return
                time.sleep(0.1)

        threading.Thread(target=pump_in, daemon=True).start()
        threading.Thread(target=watch_close, daemon=True).start()
        try:
            while True:
                data = proc.stdout.read1(65536)
                if not data:
                    break
                channel.sendall(data)
        except (OSError, EOFError):
            pass
        code = proc.wait()
        try:
            channel.send_exit_status(code)
            channel.close()
        except (OSError, EOFError):
            pass


server = TestServer()
ADDR = f"127.0.0.1:{server.port}"
store = ssh.Store(db.DB_PATH)
known = ssh.known_hosts_for(db.DB_PATH)
if known.path.exists():
    known.path.unlink()  # left by an earlier run next to the same temporary database

# ---- DPAPI and addresses ----
blob = ssh.protect(PASSWORD)
check("DPAPI: the secret is stored encrypted and comes back", blob and PASSWORD not in blob and ssh.unprotect(blob) == PASSWORD)
check("DPAPI: garbage gives an empty secret, not an exception", ssh.unprotect("bm90IGEgYmxvYg==") == "" and ssh.unprotect("") == "")
check("addresses are parsed", ssh.parse_address("vasya@10.0.0.5:2222") == ("vasya", "10.0.0.5", 2222)
      and ssh.parse_address("ssh://h") == ("", "h", 0) and ssh.parse_address("[::1]:22") == ("", "::1", 22)
      and ssh.parse_address("u@host") == ("u", "host", 0))
check("an unsaved address without a user is refused with a hint", "pass user" in ssh.resolve(store, "10.1.1.1"))
t = ssh.resolve(store, f"{USER}@{ADDR}")
check("an unsaved address becomes a target", isinstance(t, ssh.Target) and t.port == server.port and t.user == USER
      and t.session_name == f"{USER}@127.0.0.1:{server.port}", t)

# ---- the gate: a new key opens the window; cancelling refuses; Telegram gets a refusal ----
asked = []
refusal, is_err, confirmed = ssh.gate(store, known, {"host": f"{USER}@{ADDR}"}, lambda info: asked.append(info) or None)
check("gate: a new host shows the window with the fingerprint and a password field",
      asked and asked[0]["host_key"] == "new" and asked[0]["fingerprint"] == ssh.fingerprint(server.host_key)
      and not asked[0]["saved"], asked)
check("gate: cancelled in the window → not an error, no key stored", "cancelled" in refusal and not is_err
      and not known.path.exists())
refusal, is_err, _ = ssh.gate(store, known, {"host": f"{USER}@{ADDR}"}, None)
check("gate without a window (Telegram, scheduler) refuses an unconfirmed host", is_err and "without the user" in refusal, refusal)
refusal, is_err, _ = ssh.gate(store, known, {"host": f"{USER}@127.0.0.1:1"}, lambda i: {"password": ""})
check("gate: an unreachable host is an error before any window", is_err and "cannot reach" in refusal, refusal)

mgr = ssh.Manager(db.DB_PATH)
check("without the gate an unknown host key is refused by the server side too",
      "not confirmed" in mgr.connect(f"{USER}@{ADDR}"))

# accept the key, give the password without saving it
refusal, is_err, confirmed = ssh.gate(store, known, {"host": f"{USER}@{ADDR}"},
                                      lambda info: {"password": PASSWORD, "remember": False})
check("gate: confirmed → key stored, password handed over once, not saved", not refusal and confirmed
      and known.status("127.0.0.1", server.port, server.host_key) == "known" and not store.hosts())

reply = mgr.connect(f"{USER}@{ADDR}")
check("ssh_connect by password: connected, the reply names the session, folder and sudo",
      reply.startswith("Connected") and posix(HOME) in reply and "sudo works: the harness" in reply, reply)
check("the password never appears in the reply", PASSWORD not in reply)
check("the pending password was taken once", store.take_pending(f"{USER}@127.0.0.1:{server.port}") == "")
check("open sessions are published for the SSH tab", [r["name"] for r in store.sessions()] == [f"{USER}@127.0.0.1:{server.port}"])
check("ssh_connect again: already connected", "Already connected" in mgr.connect(f"{USER}@{ADDR}"))
refusal, is_err, confirmed = ssh.gate(store, known, {"host": f"{USER}@{ADDR}"}, lambda i: 1 / 0)
check("gate: an open session needs no window", (refusal, is_err, confirmed) == ("", False, False))

# ---- commands ----
if BASH is None:
    print("SKIP command checks: Git Bash not found")
else:
    out = mgr.run("echo hello; echo oops >&2; exit 3")
    check("ssh_run: output (stderr too) and the exit code", "hello" in out and "oops" in out and "exit code 3" in out
          and "run_id=" in out and ssh.PID_MARK not in out and ssh.CWD_MARK not in out, out)
    (HOME / "sub").mkdir()
    out = mgr.run("cd sub && pwd")
    out2 = mgr.run("pwd")
    check("cd is remembered between calls", out2.split("]\n", 1)[1].strip() == posix(HOME / "sub"), out2)
    check("the reply header shows the session and folder", f"folder {posix(HOME / 'sub')}" in out2, out2)
    out = mgr.run("pwd", cwd="..")
    check("cwd relative to the current folder", out.split("]\n", 1)[1].strip() == posix(HOME), out)
    out = mgr.run("export X=1; cd ..")
    check("variables do not survive", mgr.run("echo \"[$X]\"").split("]\n", 1)[1].strip() == "[]")
    mgr.run("cd ~/sub")
    out = mgr.run("cat; echo after-cat")
    check("stdin is closed: cat does not hang", "after-cat" in out and "exit code 0" in out, out)
    out = mgr.run("printf '\\033[31mred\\033[0m plain\\r\\n'")
    check("ANSI colors and CRLF are cleaned", "red plain" in out and "\x1b" not in out and "\r" not in out, repr(out))
    out = mgr.run("sudo echo root-thing")
    check("sudo gets the password through SUDO_ASKPASS", "SUDO-OK" in out and "root-thing" in out, out)
    check("the password is not in the command line", all(PASSWORD not in c for c in server.commands))
    out = mgr.run("echo $SAI_SUDO_PW | wc -c")
    check("without sudo in the command the password is not sent at all", out.split("]\n", 1)[1].strip() == "1", out)
    out = mgr.run("echo start; sleep 6; echo finish")
    check("a long command stays in the background with a run_id", "still running" in out and "ssh_output" in out
          and "ssh_stop" in out, out)
    rid = int(re.search(r"run_id=(\d+)", out).group(1))
    check("ssh_hosts shows the running command", f"running run_id {rid}" in mgr.describe())
    time.sleep(5)
    out = mgr.output(rid)
    check("ssh_output gives the rest and the exit code", "finish" in out and "exit code 0" in out, out)
    out = mgr.run("echo begin; sleep 30; echo never")
    rid = int(re.search(r"run_id=(\d+)", out).group(1))
    stopped = mgr.stop(rid)
    check("ssh_stop stops a running command", "was stopped" in stopped and "stopped by ssh_stop" in mgr.output(rid)
          and "never" not in mgr.output(rid), mgr.output(rid))
    check("ssh_stop of a finished command says so", "is not running" in mgr.stop(rid))
    check("unknown run_id is an error", mgr.output(999).startswith(ERROR_PREFIX))

    # ---- the connection drops: the next command reconnects ----
    session = mgr.pick()
    server.drop_all()
    time.sleep(0.5)
    out = mgr.run("echo back")
    check("a dropped connection is restored by the next command", "back" in out and "restored" in out, out)
    check("the folder survives a reconnect", f"folder {posix(HOME / 'sub')}" in out, out)
    mgr.run("cd ~")

    # ---- SFTP ----
    w = mgr.write("conf/app.ini", "```ini\n[main]\nkey = 1\n```")
    check("ssh_write creates a file and its folder, strips the fence", "created" in w
          and (HOME / "conf" / "app.ini").read_bytes() == b"[main]\nkey = 1\n", w)
    check("ssh_write does not overwrite without overwrite=true", "already exists" in mgr.write("conf/app.ini", "x"))
    (HOME / "conf" / "win.txt").write_bytes(b"a\r\nb\r\n")
    w = mgr.write("conf/win.txt", "c\nd", overwrite=True)
    check("overwrite keeps CRLF and makes .bak", (HOME / "conf" / "win.txt").read_bytes() == b"c\r\nd\r\n"
          and (HOME / "conf" / "win.txt.bak").read_bytes() == b"a\r\nb\r\n", w)
    mgr.write("conf/app.ini", "more = 2", append=True)
    check("append adds to the end", (HOME / "conf" / "app.ini").read_bytes() == b"[main]\nkey = 1\nmore = 2\n")
    w = mgr.write("bad.json", "{oops", overwrite=False)
    check("JSON is checked: a warning, the file is written", "Warning" in w and (HOME / "bad.json").exists(), w)
    r = mgr.read("conf/app.ini")
    check("ssh_read reads a file", r == "[main]\nkey = 1\nmore = 2\n", r)
    check("ssh_read of a folder lists it", "conf/" in mgr.read("~") and "app.ini" in mgr.read("conf"))
    (HOME / "big.txt").write_text("x" * 25000)
    r = mgr.read("big.txt")
    check("a long file is read in parts with an offset hint", "offset=" in r and len(r) < 12000, r[-200:])
    r2 = mgr.read("big.txt", offset=int(re.search(r"offset=(\d+)", r).group(1)))
    check("reading on from the offset", r2.startswith("x"))
    (HOME / "bin.dat").write_bytes(b"\0\1\2" * 10)
    check("a binary file is refused with a hint", "binary" in mgr.read("bin.dat"))
    check("a missing file is an error", mgr.read("nope.txt").startswith(ERROR_PREFIX))
    local = TMP / "local"
    local.mkdir()
    (local / "up.txt").write_text("upload me")
    up = mgr.upload(local / "up.txt", "conf/")
    check("ssh_upload into a remote folder", (HOME / "conf" / "up.txt").read_text() == "upload me", up)
    check("ssh_upload does not overwrite without overwrite=true", "already exists" in mgr.upload(local / "up.txt", "conf/up.txt"))
    (local / "got").mkdir()
    down = mgr.download("conf/app.ini", local / "got")
    check("ssh_download into a local folder", (local / "got" / "app.ini").read_text() == "[main]\nkey = 1\nmore = 2\n", down)
    down = mgr.download("conf/up.txt", local / "copy.txt")
    check("ssh_download to a file name", (local / "copy.txt").read_text() == "upload me", down)
    check("ssh_download does not overwrite without overwrite=true", "already exists" in mgr.download("conf/up.txt", local / "copy.txt"))

check("ssh_hosts lists the open session, never the password", "Open sessions" in mgr.describe()
      and PASSWORD not in mgr.describe())
check("ssh_close closes the session", "is closed" in mgr.close() and not store.sessions() and mgr.pick().startswith(ERROR_PREFIX))

# ---- saved hosts: key login, a saved password, a wrong saved password is dropped ----
store.save("lab", "127.0.0.1", server.port, USER, "key", str(KEY_PATH))
refusal, is_err, confirmed = ssh.gate(store, known, {"host": "lab"}, lambda i: 1 / 0)
check("gate: a saved host with a known key and a key login needs no window", (refusal, is_err, confirmed) == ("", False, False))
reply = mgr.connect("lab")
check("login by key file", reply.startswith('Connected: session "lab"') and "sudo works only where" in reply, reply)
mgr.close("lab")
store.save("pw", "127.0.0.1", server.port, USER, "password", password="wrong")
reply = mgr.connect("pw")
check("a wrong saved password fails and is removed", "authentication failed" in reply and "removed" in reply
      and store.get("pw").secret == "", reply)
asked.clear()
refusal, is_err, confirmed = ssh.gate(store, known, {"host": "pw"}, lambda info: asked.append(info) or {"password": PASSWORD, "remember": True})
check("gate: a saved host without a password asks for it and saves it", asked and asked[0]["need_password"]
      and confirmed and ssh.unprotect(store.get("pw").secret) == PASSWORD)
check("then it connects with the saved password", mgr.connect("pw").startswith("Connected"))
mgr.close_all()
check("pick with no sessions tells to connect", "ssh_connect" in mgr.pick())

# ---- a changed host key is refused ----
other = paramiko.RSAKey.generate(2048)
known.forget("127.0.0.1", server.port)
known.add("127.0.0.1", server.port, other)
refusal, is_err, _ = ssh.gate(store, known, {"host": "lab"}, lambda i: {"password": ""})
check("gate: a changed host key is refused as an error", is_err and "CHANGED" in refusal, refusal)
check("the server side refuses a changed key too", "CHANGED" in mgr.connect("lab"))
check("forget removes the key", known.forget("127.0.0.1", server.port) and known.status("127.0.0.1", server.port, other) == "new")

# ---- the router: before_call runs before ssh_connect, its window counts as the confirmation ----
from core.mcp_manager import ToolInfo  # noqa: E402
from core.tools import Catalog, ToolRouter  # noqa: E402

tool = ToolInfo(server="toolbox", name="ssh_connect", description="", input_schema={
    "type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]}, read_only=False)


class FakeManager:
    calls = []

    def call(self, server, name, args, timeout):
        self.calls.append(name)
        return "Connected", False


confirms = []
router = ToolRouter(FakeManager(), Catalog([tool]), confirm=lambda tid, a: confirms.append(tid) or True)
router.before_call = lambda t, a: ("", False, True)
check("router: the gate's window replaces the ask window", router.handle("call_tool", {"tool": "toolbox.ssh_connect",
      "arguments": {"host": "x"}}) == "Connected" and not confirms)
router.before_call = lambda t, a: ("", False, False)
router.handle("call_tool", {"tool": "toolbox.ssh_connect", "arguments": {"host": "x"}})
check("router: without the gate's window the usual confirmation asks", confirms == ["toolbox.ssh_connect"])
router.before_call = lambda t, a: ("cannot reach x", True, False)
FakeManager.calls.clear()
r1 = router.handle("call_tool", {"tool": "toolbox.ssh_connect", "arguments": {"host": "x"}})
check("router: a gate refusal is an error result and the tool is not called", r1.startswith(ERROR_PREFIX) and not FakeManager.calls, r1)
router.handle("call_tool", {"tool": "toolbox.ssh_connect", "arguments": {"host": "x"}})
r3 = router.handle("call_tool", {"tool": "toolbox.ssh_connect", "arguments": {"host": "x"}})
check("router: a gate that keeps failing is blocked like a repeating error", "was not called" in r3 and router.stuck, r3)

# ---- the MCP server registers the tools ----
from core.mcp_manager import load_config  # noqa: E402
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from model_view import McpManager  # noqa: E402
from core.tools import TOOL_GROUPS  # noqa: E402

manager = McpManager()
try:
    manager.connect_all(load_config(TMP / "mcp.json", db.DB_PATH))
    names = {t.name for t in manager.all_tools()}
    want = set(TOOL_GROUPS["SSH"])
    check("tools_server has all SSH tools", want <= names, want - names)
    info = {t.name: t for t in manager.all_tools()}
    check("reading tools run without asking, acting ones ask", info["ssh_read"].read_only and info["ssh_hosts"].read_only
          and info["ssh_output"].read_only and not info["ssh_run"].read_only and not info["ssh_connect"].read_only
          and not info["ssh_write"].read_only)
    check("ssh_connect has no password argument", "password" not in str(info["ssh_connect"].input_schema))
    text, _ = manager.call("toolbox", "ssh_hosts", {})
    check("ssh_hosts through MCP lists the saved hosts", "lab:" in text and "pw:" in text and PASSWORD not in text, text)
    text, is_err = manager.call("toolbox", "ssh_run", {"command": "ls"})
    check("ssh_run without a session tells to connect", is_err and "ssh_connect" in text, text)
finally:
    manager.shutdown()

# ---- the connection window and the SSH tab ----
from PySide6.QtWidgets import QApplication  # noqa: E402
app = QApplication.instance() or QApplication([])
from ui.ssh_panel import SshConnectDialog, SshPanel  # noqa: E402

dlg = SshConnectDialog({"session": "a@b", "address": "a@b", "saved": False, "host_key": "new", "key_type": "ssh-rsa",
                        "fingerprint": "SHA256:abc", "need_password": False})
dlg.password.setText("pw1")
dlg.remember.setChecked(True)
check("window: a new host shows the password field and the save box", dlg.answer() == {"password": "pw1", "remember": True})
dlg = SshConnectDialog({"session": "lab", "address": "a@b", "saved": True, "host_key": "new", "key_type": "ssh-rsa",
                        "fingerprint": "SHA256:abc", "need_password": False})
check("window: a saved key host only confirms the key", dlg.password is None and dlg.answer() == {"password": "", "remember": False})

panel = SshPanel(call_tool=lambda name, args: ("closed", False))
panel.new_host()
panel.name.setText("web1")
panel.address.setText("root@10.0.0.9:2200")
panel.user.setText("ignored")
panel.auth.setCurrentIndex(panel.auth.findData("password"))
panel.password.setText("pw2")
check("tab: save a host (address with user and port)", panel.save_host())
t = store.get("web1")
check("tab: the host is stored with the encrypted password", t and t.user == "root" and t.port == 2200
      and t.auth == "password" and ssh.unprotect(t.secret) == "pw2")
panel.password.clear()
panel.user.setText("admin")
panel.save_host()
check("tab: saving with an empty password keeps the old one", ssh.unprotect(store.get("web1").secret) == "pw2")
panel.forget_password()
check("tab: forget password", store.get("web1").secret == "")
check("tab: lists the hosts", any("web1" in panel.hosts.item(i).text() for i in range(panel.hosts.count())))

print("ALL OK" if ok_all else "SOME FAILED")
