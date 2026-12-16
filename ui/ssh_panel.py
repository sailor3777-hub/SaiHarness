"""The SSH tab (saved hosts, open sessions) and the connection window that ssh_connect opens (core/ssh.py, gate).

Passwords typed here are stored DPAPI-encrypted (core.ssh.Store) and never shown again; the model never sees them.
Open sessions live in the MCP server process; the tab reads them from the ssh_sessions table and closes one by
calling the ssh_close tool directly (no confirmation: it is the user's own button).
"""
import threading

from PySide6.QtCore import QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from core import db, ssh

REFRESH_MS = 3000


def _store() -> ssh.Store:
    return ssh.Store(db.DB_PATH)


def _known() -> ssh.KnownHosts:
    return ssh.known_hosts_for(db.DB_PATH)


class SshConnectDialog(QDialog):
    """Shown before ssh_connect when the user has to confirm a new host key or give a password."""

    def __init__(self, info: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("SSH connection")
        layout = QVBoxLayout(self)
        head = QLabel(f"The agent wants to connect to <b>{info['address']}</b>"
                      + (f" (saved host \"{info['session']}\")" if info.get("saved") else "") + ".")
        head.setWordWrap(True)
        layout.addWidget(head)

        if info.get("host_key") == "new":
            note = QLabel("First connection to this server. Check that this is the server's key fingerprint "
                          "(on the server: <code>ssh-keygen -lf /etc/ssh/ssh_host_*_key.pub</code>):")
            note.setWordWrap(True)
            layout.addWidget(note)
            fp = QLineEdit(f"{info.get('key_type', '')}  {info.get('fingerprint', '')}")
            fp.setReadOnly(True)
            fp.setFont(QFont("Consolas"))
            layout.addWidget(fp)

        self.password: QLineEdit | None = None
        if info.get("need_password") or not info.get("saved"):
            self.password = QLineEdit()
            self.password.setEchoMode(QLineEdit.Password)
            self.password.setPlaceholderText("Password" if info.get("need_password")
                                             else "Password (empty: log in with SSH keys / ssh-agent)")
            layout.addWidget(self.password)
            hint = QLabel("The password goes to the SSH connection only; the model does not see it. It is also used "
                          "for sudo.")
            hint.setObjectName("status")
            hint.setWordWrap(True)
            layout.addWidget(hint)

        self.remember = QCheckBox("Save the password (encrypted) on the SSH tab" if info.get("saved")
                                  else "Save this host on the SSH tab (with the password, encrypted)")
        self.remember.setVisible(self.password is not None)
        layout.addWidget(self.remember)

        buttons = QDialogButtonBox()
        self.connect_btn = buttons.addButton("Connect", QDialogButtonBox.AcceptRole)
        buttons.addButton("Cancel", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        if self.password is not None:
            self.password.setFocus()
        self.resize(520, self.sizeHint().height())

    def answer(self) -> dict:
        return {"password": self.password.text() if self.password is not None else "",
                "remember": not self.remember.isHidden() and self.remember.isChecked()}


class SshPanel(QWidget):
    """Saved hosts (name, address, login) and the open sessions."""

    _closed = Signal(str)

    def __init__(self, call_tool=None):
        super().__init__()
        self.call_tool = call_tool  # call_tool(name, arguments) -> (text, is_error), blocking (the MCP manager)
        self._editing: str | None = None  # the saved name of the host in the form

        title = QLabel("Saved hosts")
        title.setObjectName("title")
        self.hosts = QListWidget()
        self.hosts.currentItemChanged.connect(lambda *_: self._load_current())

        self.name = QLineEdit()
        self.name.setPlaceholderText("web1: the agent connects by this name")
        self.address = QLineEdit()
        self.address.setPlaceholderText("10.0.0.5 or server.example.com")
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(ssh.PORT)
        self.user = QLineEdit()
        self.auth = QComboBox()
        for key, label in ssh.AUTH_KINDS.items():
            self.auth.addItem(label, key)
        self.key_path = QLineEdit()
        self.key_path.setPlaceholderText("empty: keys from ~/.ssh and ssh-agent")
        browse = QPushButton("…")
        browse.setFixedWidth(32)
        browse.clicked.connect(self._browse_key)
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_path, 1)
        key_row.addWidget(browse)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.auth.currentIndexChanged.connect(self._update_form)

        form = QFormLayout()
        form.addRow("Name", self.name)
        form.addRow("Address", self.address)
        form.addRow("Port", self.port)
        form.addRow("User", self.user)
        form.addRow("Login", self.auth)
        form.addRow("Key file", key_row)
        form.addRow("Password", self.password)

        self.new_btn = QPushButton("New")
        self.save_btn = QPushButton("Save")
        self.delete_btn = QPushButton("Delete")
        self.forget_pw_btn = QPushButton("Forget password")
        self.forget_key_btn = QPushButton("Forget host key")
        self.forget_key_btn.setToolTip("Removes the server's key from data/ssh/known_hosts: the next connection shows\n"
                                       "the new fingerprint for confirmation. Use it when the server was reinstalled.")
        self.new_btn.clicked.connect(self.new_host)
        self.save_btn.clicked.connect(self.save_host)
        self.delete_btn.clicked.connect(self.delete_host)
        self.forget_pw_btn.clicked.connect(self.forget_password)
        self.forget_key_btn.clicked.connect(self.forget_host_key)
        row1 = QHBoxLayout()
        for b in (self.new_btn, self.save_btn, self.delete_btn):
            row1.addWidget(b)
        row1.addStretch(1)
        row2 = QHBoxLayout()
        row2.addWidget(self.forget_pw_btn)
        row2.addWidget(self.forget_key_btn)
        row2.addStretch(1)

        self.status = QLabel("")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)

        sessions_title = QLabel("Open sessions")
        sessions_title.setObjectName("title")
        self.sessions = QListWidget()
        self.disconnect_btn = QPushButton("Disconnect")
        self.disconnect_btn.clicked.connect(self.disconnect_selected)
        note = QLabel("Sessions stay open while the app runs and reconnect by themselves. Enable the SSH tools on the "
                      "Tools tab; the agent connects with ssh_connect.")
        note.setObjectName("status")
        note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addWidget(title)
        layout.addWidget(self.hosts, 1)
        layout.addLayout(form)
        layout.addLayout(row1)
        layout.addLayout(row2)
        layout.addWidget(self.status)
        layout.addWidget(sessions_title)
        layout.addWidget(self.sessions, 1)
        layout.addWidget(self.disconnect_btn)
        layout.addWidget(note)

        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.reload_sessions)
        self._closed.connect(self._on_closed)
        self.reload()
        self.new_host()

    # --- lists ---

    def reload(self, select: str | None = None):
        self.hosts.blockSignals(True)
        self.hosts.clear()
        for t in _store().hosts():
            item = QListWidgetItem(f"{t.name}  —  {t.address}" + ("  🔑" if t.secret else ""))
            item.setData(0x0100, t.name)
            self.hosts.addItem(item)
            if t.name == select:
                self.hosts.setCurrentItem(item)
        self.hosts.blockSignals(False)
        self.reload_sessions()

    def reload_sessions(self):
        try:
            rows = _store().sessions()
        except Exception:  # noqa: BLE001 - the database is busy: next time
            return
        current = self.sessions.currentItem().data(0x0100) if self.sessions.currentItem() else None
        self.sessions.clear()
        for r in rows:
            text = f"{r['name']}  —  {r['address']}  ·  {r['cwd']}  ·  since {r['since']}"
            if r["running"]:
                text += f"  ·  running: {r['running']}"
            item = QListWidgetItem(text)
            item.setData(0x0100, r["name"])
            self.sessions.addItem(item)
            if r["name"] == current:
                self.sessions.setCurrentItem(item)
        self.disconnect_btn.setEnabled(bool(rows) and self.call_tool is not None)

    def showEvent(self, event):
        super().showEvent(event)
        self.reload_sessions()
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    # --- the form ---

    def _update_form(self):
        is_key = self.auth.currentData() == "key"
        self.key_path.setEnabled(is_key)
        self.password.setPlaceholderText(
            ("saved; type to replace" if self._has_password() else "for sudo / the key passphrase (optional)")
            if is_key else ("saved; type to replace" if self._has_password() else "the login password"))

    def _has_password(self) -> bool:
        t = _store().get(self._editing) if self._editing else None
        return bool(t and t.secret)

    def _load_current(self):
        item = self.hosts.currentItem()
        t = _store().get(item.data(0x0100)) if item else None
        if t is None:
            return
        self._editing = t.name
        self.name.setText(t.name)
        self.address.setText(t.host)
        self.port.setValue(t.port)
        self.user.setText(t.user)
        self.auth.setCurrentIndex(max(0, self.auth.findData(t.auth)))
        self.key_path.setText(t.key_path)
        self.password.clear()
        self.delete_btn.setEnabled(True)
        self.forget_pw_btn.setEnabled(bool(t.secret))
        self.forget_key_btn.setEnabled(True)
        self._update_form()

    def new_host(self):
        self._editing = None
        self.hosts.clearSelection()
        self.hosts.setCurrentItem(None)
        for w in (self.name, self.address, self.user, self.key_path, self.password):
            w.clear()
        self.port.setValue(ssh.PORT)
        self.auth.setCurrentIndex(0)
        self.delete_btn.setEnabled(False)
        self.forget_pw_btn.setEnabled(False)
        self.forget_key_btn.setEnabled(False)
        self._update_form()

    def _browse_key(self):
        path, _ = QFileDialog.getOpenFileName(self, "SSH private key", self.key_path.text() or "")
        if path:
            self.key_path.setText(path)

    def save_host(self) -> bool:
        name, host, user = self.name.text().strip(), self.address.text().strip(), self.user.text().strip()
        if not name or not host or not user:
            self.status.setText("Name, address and user are needed.")
            return False
        a_user, a_host, a_port = ssh.parse_address(host)
        host, user = a_host, a_user or user
        port = a_port or self.port.value()
        existing = _store().get(name)
        if existing is not None and existing.name != self._editing:
            self.status.setText(f"A host named \"{existing.name}\" already exists.")
            return False
        auth = self.auth.currentData()
        typed = self.password.text()
        if auth == "password" and not typed and not self._has_password():
            self.status.setText("Saved without a password: the connection window will ask for it.")
        else:
            self.status.setText(f"Saved \"{name}\".")
        _store().save(name, host, port, user, auth, self.key_path.text() if auth == "key" else "",
                      password=typed if typed else None, old_name=self._editing)
        self._editing = name
        self.reload(select=name)
        self._load_current()
        return True

    def delete_host(self):
        if not self._editing:
            return
        if QMessageBox.question(self, "Delete the host?", f"Delete \"{self._editing}\" and its saved password?"
                                ) != QMessageBox.Yes:
            return
        _store().delete(self._editing)
        self.status.setText(f"Deleted \"{self._editing}\".")
        self.reload()
        self.new_host()

    def forget_password(self):
        if self._editing:
            _store().set_password(self._editing, "")
            self.status.setText(f"The password of \"{self._editing}\" is forgotten.")
            self.reload(select=self._editing)
            self._load_current()

    def forget_host_key(self):
        t = _store().get(self._editing) if self._editing else None
        if t is None:
            return
        removed = _known().forget(t.host, t.port)
        self.status.setText(f"The host key of {t.host}:{t.port} is forgotten: the next connection asks to confirm it."
                            if removed else f"No key of {t.host}:{t.port} is stored.")

    # --- sessions ---

    def disconnect_selected(self):
        item = self.sessions.currentItem() or (self.sessions.item(0) if self.sessions.count() == 1 else None)
        if item is None or self.call_tool is None:
            self.status.setText("Choose a session.")
            return
        name = item.data(0x0100)
        self.disconnect_btn.setEnabled(False)

        def work():
            text, _ = self.call_tool("ssh_close", {"session": name})
            self._closed.emit(text)
        threading.Thread(target=work, daemon=True, name="ssh-close").start()

    def _on_closed(self, text: str):
        self.status.setText(text)
        self.reload_sessions()
