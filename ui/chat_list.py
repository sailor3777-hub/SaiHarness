import json

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QListWidget, QListWidgetItem, QLabel,
    QMenu, QInputDialog, QMessageBox, QComboBox, QSplitter, QTreeWidget, QTreeWidgetItem,
    QDialog, QDialogButtonBox, QButtonGroup,
)

from core import about, db
from ui import themes

SPLIT_KEY = "chats_split"     # app_settings: heights of the Chats list and the Projects section (JSON list)
OPEN_KEY = "projects_open"    # app_settings: ids of the expanded projects (JSON list)
NEW_CHAT_TEXT = "+ New chat"
MODE_CHATS, MODE_TIME = "chats", "time"  # what the middle panel shows (not saved: the app always starts with Chats)

# what a row of the projects tree is (Qt.UserRole + 1)
KIND_PROJECT, KIND_CHAT, KIND_NEW = "project", "chat", "new"
KIND_ROLE = Qt.UserRole + 1


class ProjectPicker(QDialog):
    """Choose the project a chat goes to (with a way to create one right here)."""

    def __init__(self, parent=None, chat_title: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Add to project")
        self.list = QListWidget()
        self.new_btn = QPushButton("New project…")
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Move \"{chat_title}\" to the project:" if chat_title else "Project:"))
        layout.addWidget(self.list)
        row = QHBoxLayout()
        row.addWidget(self.new_btn)
        row.addStretch(1)
        row.addWidget(self.buttons)
        layout.addLayout(row)
        self.new_btn.clicked.connect(self._new)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.list.itemDoubleClicked.connect(lambda _item: self.accept())
        self.list.currentItemChanged.connect(lambda *_: self._sync())
        self._fill()

    def _fill(self, select_id: int | None = None):
        self.list.clear()
        for row in db.list_projects():
            item = QListWidgetItem(row["name"])
            item.setData(Qt.UserRole, row["id"])
            self.list.addItem(item)
            if row["id"] == select_id:
                self.list.setCurrentItem(item)
        if self.list.currentItem() is None and self.list.count():
            self.list.setCurrentRow(0)
        self._sync()

    def _sync(self):
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(self.list.currentItem() is not None)

    def _new(self):
        name = ask_project_name(self)
        if name:
            self._fill(db.create_project(name))

    def project_id(self) -> int | None:
        item = self.list.currentItem()
        return item.data(Qt.UserRole) if item else None


def ask_project_name(parent, title: str = "New project", text: str = "") -> str:
    """The name of a new or renamed project, or "" if cancelled."""
    name, ok = QInputDialog.getText(parent, title, "Project name:", text=text)
    return name.strip() if ok else ""


class ChatList(QWidget):
    chat_selected = Signal(object)  # int | None
    new_requested = Signal()
    new_in_project = Signal(int)    # project id: a new chat inside that project
    chat_deleted = Signal(int)
    chat_renamed = Signal(int, str)
    theme_requested = Signal(str)  # key of the theme the user chose
    mode_changed = Signal(str)     # MODE_CHATS / MODE_TIME: what the middle panel shows

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        # the Chats / Time selector: switches the middle panel between the dialog and the Time view
        self.chats_btn = QPushButton("Chats")
        self.time_btn = QPushButton("Time")
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        for btn in (self.chats_btn, self.time_btn):
            btn.setObjectName("modeButton")
            btn.setCheckable(True)
            self.mode_group.addButton(btn)
        self.chats_btn.setToolTip("Show the dialog of the current chat")
        self.time_btn.setToolTip("Show the Time view")
        self.chats_btn.setChecked(True)
        self._mode = MODE_CHATS
        title = QHBoxLayout()
        title.addWidget(self.chats_btn)
        title.addWidget(self.time_btn)
        title.addStretch(1)
        self.theme_box = QComboBox()
        self.theme_box.setToolTip("Window theme")
        for theme in themes.THEMES.values():
            self.theme_box.addItem(theme.title, theme.key)
        self.theme_box.setCurrentIndex(self.theme_box.findData(themes.current().key))
        self.new_btn = QPushButton("+ New chat")
        self.list = QListWidget()
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)

        # Projects: named groups of chats, a tree (project → its chats) under the general list
        projects = QWidget()
        p_layout = QVBoxLayout(projects)
        p_layout.setContentsMargins(0, 0, 0, 0)
        p_title = QLabel("Projects")
        p_title.setObjectName("title")
        self.new_project_btn = QPushButton("+ New project")
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setExpandsOnDoubleClick(False)  # a double click renames, a single click opens and closes
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        p_layout.addWidget(p_title)
        p_layout.addWidget(self.new_project_btn)
        p_layout.addWidget(self.tree)

        self.split = QSplitter(Qt.Vertical)
        self.split.addWidget(self.list)
        self.split.addWidget(projects)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(6)
        try:
            sizes = json.loads(db.get_setting(SPLIT_KEY) or "null")
        except ValueError:
            sizes = None
        valid = isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(v, int) and v > 0 for v in sizes)
        self.split.setSizes(sizes if valid else [500, 300])
        self._split_timer = QTimer(self)  # a drag moves the handle many times: save once it stops
        self._split_timer.setSingleShot(True)
        self._split_timer.setInterval(400)
        self._split_timer.timeout.connect(lambda: db.set_setting(SPLIT_KEY, json.dumps(self.split.sizes())))
        self.split.splitterMoved.connect(lambda *_: self._split_timer.start())

        layout.addLayout(title)
        layout.addWidget(self.theme_box)
        layout.addWidget(self.new_btn)
        layout.addWidget(self.split, 1)
        author = QLabel(about.SHORT)
        author.setObjectName("status")
        author.setToolTip(about.COPYRIGHT)
        layout.addWidget(author)

        self._current: int | None = None  # the selected chat, in either list
        self._open: set[int] = self._load_open()

        self.chats_btn.clicked.connect(lambda: self.set_mode(MODE_CHATS))
        self.time_btn.clicked.connect(lambda: self.set_mode(MODE_TIME))
        self.new_btn.clicked.connect(self.new_requested)
        self.list.itemClicked.connect(lambda _item: self.set_mode(MODE_CHATS))  # also a click on the current chat
        self.new_project_btn.clicked.connect(lambda: self.new_project())  # clicked(bool) must not become the name
        self.theme_box.activated.connect(lambda i: self.theme_requested.emit(self.theme_box.itemData(i)))
        themes.bus.changed.connect(self._sync_theme_box)
        self.list.currentItemChanged.connect(self._on_current_changed)
        self.list.itemDoubleClicked.connect(self._rename)
        self.list.customContextMenuRequested.connect(self._menu)
        self.tree.currentItemChanged.connect(self._on_tree_current)
        self.tree.itemClicked.connect(self._on_tree_clicked)
        self.tree.itemDoubleClicked.connect(self._on_tree_double)
        self.tree.itemExpanded.connect(lambda item: self._remember_open(item, True))
        self.tree.itemCollapsed.connect(lambda item: self._remember_open(item, False))
        self.tree.customContextMenuRequested.connect(self._tree_menu)

    def _sync_theme_box(self, theme):
        """The theme may have been changed outside the selector: show the current one."""
        self.theme_box.blockSignals(True)
        self.theme_box.setCurrentIndex(self.theme_box.findData(theme.key))
        self.theme_box.blockSignals(False)

    def current_id(self) -> int | None:
        return self._current

    # --- the Chats / Time selector ---

    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str):
        """Check the selector button of mode and tell the window when the mode changes."""
        (self.time_btn if mode == MODE_TIME else self.chats_btn).setChecked(True)
        if mode != self._mode:
            self._mode = mode
            self.mode_changed.emit(mode)

    # --- filling ---

    def reload(self, select_id: int | None = None):
        """Re-read both lists from the DB. Selects select_id (opening its project), otherwise keeps the current selection."""
        keep = select_id if select_id is not None else self._current
        self.list.blockSignals(True)
        self.tree.blockSignals(True)
        self.list.clear()
        self.tree.clear()
        target = None
        for row in db.list_free_chats():
            item = QListWidgetItem(row["title"])
            item.setData(Qt.UserRole, row["id"])
            self.list.addItem(item)
            if row["id"] == keep:
                target = item
        tree_target = None
        for project in db.list_projects():
            top = QTreeWidgetItem([project["name"]])
            top.setData(0, Qt.UserRole, project["id"])
            top.setData(0, KIND_ROLE, KIND_PROJECT)
            top.setFlags(Qt.ItemIsEnabled)  # clicking a project opens it, the chat selection stays
            font = top.font(0)
            font.setBold(True)
            top.setFont(0, font)
            self.tree.addTopLevelItem(top)
            new = QTreeWidgetItem([NEW_CHAT_TEXT])
            new.setData(0, Qt.UserRole, project["id"])
            new.setData(0, KIND_ROLE, KIND_NEW)
            new.setFlags(Qt.ItemIsEnabled)
            font = new.font(0)
            font.setItalic(True)
            new.setFont(0, font)
            new.setToolTip(0, f"A new chat in \"{project['name']}\"")
            top.addChild(new)
            for row in db.list_project_chats(project["id"]):
                item = QTreeWidgetItem([row["title"]])
                item.setData(0, Qt.UserRole, row["id"])
                item.setData(0, KIND_ROLE, KIND_CHAT)
                top.addChild(item)
                if row["id"] == keep:
                    tree_target = item
                    self._open.add(project["id"])
            top.setExpanded(project["id"] in self._open)
        if target is not None:
            self.list.setCurrentItem(target)
            self._current = keep
        elif tree_target is not None:
            self.tree.setCurrentItem(tree_target)
            self.tree.scrollToItem(tree_target)
            self._current = keep
        else:
            self._current = None
        self._save_open()
        self.list.blockSignals(False)
        self.tree.blockSignals(False)

    def find_chat(self, chat_id: int):
        """The row of a chat: a QListWidgetItem (general list), a QTreeWidgetItem (in a project) or None."""
        for i in range(self.list.count()):
            if self.list.item(i).data(Qt.UserRole) == chat_id:
                return self.list.item(i)
        for top in self._projects():
            for j in range(top.childCount()):
                child = top.child(j)
                if child.data(0, KIND_ROLE) == KIND_CHAT and child.data(0, Qt.UserRole) == chat_id:
                    return child
        return None

    def _projects(self):
        return [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]

    # --- selection: one current chat across both lists ---

    def _select(self, chat_id: int | None):
        if chat_id == self._current:
            return
        self._current = chat_id
        self.chat_selected.emit(chat_id)

    def _on_current_changed(self, current, _previous):
        if current is None:
            if not self.tree.selectedItems():
                self._select(None)
            return
        self.tree.blockSignals(True)
        self.tree.clearSelection()
        self.tree.setCurrentItem(None)
        self.tree.blockSignals(False)
        self._select(current.data(Qt.UserRole))

    def _on_tree_current(self, current, _previous):
        if current is None or current.data(0, KIND_ROLE) != KIND_CHAT:
            return
        self.list.blockSignals(True)
        self.list.clearSelection()
        self.list.setCurrentRow(-1)
        self.list.blockSignals(False)
        self._select(current.data(0, Qt.UserRole))

    def _on_tree_clicked(self, item, _column):
        kind = item.data(0, KIND_ROLE)
        if kind == KIND_CHAT:
            self.set_mode(MODE_CHATS)
        if kind == KIND_PROJECT:
            item.setExpanded(not item.isExpanded())
        elif kind == KIND_NEW:
            self.new_in_project.emit(item.data(0, Qt.UserRole))
        elif kind == KIND_CHAT and item.data(0, Qt.UserRole) != self._current:
            self._on_tree_current(item, None)  # a click on the already current row after a switch to the general list

    def _on_tree_double(self, item, _column):
        kind = item.data(0, KIND_ROLE)
        if kind == KIND_PROJECT:
            item.setExpanded(not item.isExpanded())  # the first click of the double click toggled it: put it back
            self._rename_project(item)
        elif kind == KIND_CHAT:
            self._rename(item)

    # --- expanded projects survive a restart ---

    def _load_open(self) -> set[int]:
        try:
            ids = json.loads(db.get_setting(OPEN_KEY) or "[]")
        except ValueError:
            return set()
        return {i for i in ids if isinstance(i, int)} if isinstance(ids, list) else set()

    def _save_open(self):
        known = {top.data(0, Qt.UserRole) for top in self._projects()}
        self._open &= known
        value = json.dumps(sorted(self._open))
        if db.get_setting(OPEN_KEY) != value:
            db.set_setting(OPEN_KEY, value)

    def _remember_open(self, item, opened: bool):
        if item.data(0, KIND_ROLE) != KIND_PROJECT:
            return
        pid = item.data(0, Qt.UserRole)
        if opened:
            self._open.add(pid)
        else:
            self._open.discard(pid)
        self._save_open()

    # --- menus ---

    def _menu(self, pos):
        item = self.list.itemAt(pos)
        if item is None:
            return
        menu = QMenu(self)
        rename = menu.addAction("Rename")
        move = menu.addAction("Add to project…")
        delete = menu.addAction("Delete")
        chosen = menu.exec(self.list.viewport().mapToGlobal(pos))
        if chosen is rename:
            self._rename(item)
        elif chosen is move:
            self.add_to_project(item.data(Qt.UserRole))
        elif chosen is delete:
            self._delete(item)

    def _tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        kind = item.data(0, KIND_ROLE) if item is not None else None
        if kind == KIND_CHAT:
            rename = menu.addAction("Rename")
            delete = menu.addAction("Delete")
            chosen = menu.exec(self.tree.viewport().mapToGlobal(pos))
            if chosen is rename:
                self._rename(item)
            elif chosen is delete:
                self._delete(item)
            return
        if kind in (KIND_PROJECT, KIND_NEW):
            top = item if kind == KIND_PROJECT else item.parent()
            new = menu.addAction("New chat")
            rename = menu.addAction("Rename project")
            delete = menu.addAction("Delete project")
            chosen = menu.exec(self.tree.viewport().mapToGlobal(pos))
            if chosen is new:
                self.new_in_project.emit(top.data(0, Qt.UserRole))
            elif chosen is rename:
                self._rename_project(top)
            elif chosen is delete:
                self._delete_project(top)
            return
        new_project = menu.addAction("New project…")
        if menu.exec(self.tree.viewport().mapToGlobal(pos)) is new_project:
            self.new_project()

    # --- chats ---

    @staticmethod
    def _chat_of(item) -> tuple[int, str]:
        if isinstance(item, QTreeWidgetItem):
            return item.data(0, Qt.UserRole), item.text(0)
        return item.data(Qt.UserRole), item.text()

    def _rename(self, item):
        chat_id, old = self._chat_of(item)
        title, ok = QInputDialog.getText(self, "Rename chat", "Name:", text=old)
        title = title.strip()
        if ok and title:
            db.rename_chat(chat_id, title)
            self.reload()
            self.chat_renamed.emit(chat_id, title)

    def _delete(self, item):
        chat_id, title = self._chat_of(item)
        answer = QMessageBox.question(self, "Delete chat", f"Delete the chat \"{title}\" with its history?")
        if answer != QMessageBox.Yes:
            return
        was_current = chat_id == self._current
        db.delete_chat(chat_id)
        self.chat_deleted.emit(chat_id)
        self._after_delete(was_current)

    def _after_delete(self, was_current: bool):
        if was_current:
            self.reload(select_id=-1)  # nothing selected
            first = self.list.item(0)
            if first is not None:
                self.list.setCurrentItem(first)  # emits chat_selected
            else:
                self._current = None
                self.chat_selected.emit(None)
        else:
            self.reload()

    def add_to_project(self, chat_id: int, project_id: int | None = None) -> bool:
        """Moves a chat from the general list into a project (asks which one when project_id is None)."""
        if project_id is None:
            chat = db.get_chat(chat_id)
            picker = ProjectPicker(self, chat["title"] if chat else "")
            if picker.exec() != QDialog.Accepted or picker.project_id() is None:
                return False
            project_id = picker.project_id()
        db.set_chat_project(chat_id, project_id)
        self._open.add(project_id)
        self.reload()
        return True

    # --- projects ---

    def new_project(self, name: str | None = None) -> int | None:
        name = name if name is not None else ask_project_name(self)
        if not name:
            return None
        project_id = db.create_project(name)
        self.reload()
        return project_id

    def _rename_project(self, top):
        name = ask_project_name(self, "Rename project", top.text(0))
        if name:
            db.rename_project(top.data(0, Qt.UserRole), name)
            self.reload()

    def _delete_project(self, top):
        project_id = top.data(0, Qt.UserRole)
        count = len(db.list_project_chats(project_id))
        what = f" and its {count} chat{'s' if count != 1 else ''}" if count else ""
        answer = QMessageBox.question(
            self, "Delete project", f"Delete the project \"{top.text(0)}\"{what}? This cannot be undone."
        )
        if answer != QMessageBox.Yes:
            return
        self.delete_project(project_id)

    def delete_project(self, project_id: int):
        """Deletes a project with its chats (no question: the caller asked)."""
        ids = db.delete_project(project_id)
        was_current = self._current in ids
        for chat_id in ids:
            self.chat_deleted.emit(chat_id)
        self._open.discard(project_id)
        self._after_delete(was_current)
