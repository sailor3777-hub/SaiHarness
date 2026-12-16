import json
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QProcess
from PySide6.QtWidgets import QMainWindow, QSplitter, QStackedWidget

from core import agent_loop, compact, db, diag, imagegen, images, llm, memory, ssh, subagent, vision
from core.agent import hosttools
from core.context_builder import build_messages, estimate_request_tokens
from core.files import Selection
from core.tools import DELEGATE_TOOL, META_TOOLS, Catalog, ToolRouter, describe_call, result_label
from ui.chat_list import MODE_CHATS, MODE_TIME, ChatList
from ui.chat_view import ChatView
from ui import themes
from ui.context_panel import ContextPanel
from ui.permission import PermissionBroker
from ui.request_dialog import RequestDialog
from ui.telegram_bridge import TelegramBridge
from ui.scheduler import Scheduler
from ui.time_view import TimeView
from worker import CONTEXT_SAFETY, ChatStreamer, CompactThread, ContextLimitRequest

TITLE_MAX = 40
SCALE_MIN, SCALE_MAX = 0.6, 2.0   # the range within which the server's measurements may correct our token estimate
MIN_TOKENS_TO_CALIBRATE = 300     # on short requests the ratio is too noisy


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")
LIMIT_TTL = 20.0  # how often to re-check with the server how much context the loaded model has
LOCK_NOTE = "The model is locked to this chat: it is not changed after the first message."
SPLITTER_KEY = "splitter_sizes"  # app_settings: panel widths [chats, dialog, context] as JSON
LAST_PROFILE_KEY = "last_profile"  # app_settings: the profile the user chose last, for new chats after a restart
DEFAULT_SIZES = [240, 760, 400]
PANEL_MIN_WIDTH = 120


def _saved_sizes() -> list[int] | None:
    try:
        sizes = json.loads(db.get_setting(SPLITTER_KEY) or "null")
    except ValueError:
        return None
    if isinstance(sizes, list) and len(sizes) == 3 and all(isinstance(s, int) and s > 0 for s in sizes):
        return sizes
    return None


class MainWindow(QMainWindow):
    def __init__(self, mcp_config: Path | None = None, connect_mcp: bool = True):
        super().__init__()
        self.setWindowTitle("SaiHarness")
        self.resize(1400, 850)
        self.chat_list = ChatList()
        self.chat_view = ChatView()
        self.time_view = TimeView()
        # the middle panel: the dialog or the Time view, by the Chats / Time selector; the dialog only hides,
        # so the input, the current chat and a running reply stay as they are
        self.center = QStackedWidget()
        self.center.addWidget(self.chat_view)
        self.center.addWidget(self.time_view)
        self.context = ContextPanel(mcp_config, connect_mcp)
        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self.chat_list)
        splitter.addWidget(self.center)
        splitter.addWidget(self.context)
        splitter.setChildrenCollapsible(False)  # a panel can be made narrow, but never disappears by accident
        splitter.setHandleWidth(6)
        # the stack's minimum width comes from its pages, so they are made narrow-able too
        for panel in (self.chat_list, self.center, self.chat_view, self.time_view, self.context):
            panel.setMinimumWidth(PANEL_MIN_WIDTH)
        splitter.setSizes(_saved_sizes() or DEFAULT_SIZES)
        splitter.setStretchFactor(1, 1)
        self._save_sizes_timer = QTimer(self)  # a drag moves the handle many times: save once it stops
        self._save_sizes_timer.setSingleShot(True)
        self._save_sizes_timer.setInterval(400)
        self._save_sizes_timer.timeout.connect(lambda: db.set_setting(SPLITTER_KEY, json.dumps(splitter.sizes())))
        splitter.splitterMoved.connect(lambda *_: self._save_sizes_timer.start())
        self.splitter = splitter
        self.setCentralWidget(splitter)

        self.chat_id: int | None = None
        self.stream: dict | None = None  # active generation: id, chat_id, thread, content, reasoning
        self.compaction: CompactThread | None = None  # a running chat compaction (one at a time, never with a reply)
        self._compact_threads: set[CompactThread] = set()
        self._stream_seq = 0
        self._threads: set[ChatStreamer] = set()
        self.last_requests: dict[int, dict] = {}  # chat_id -> the last request sent (in memory only)
        self._free_choice: str | None = None  # the user's last profile choice in an unlocked chat
        self.selector = self.context.model_selector
        self.files_panel = self.context.files_panel
        self.limit_req = ContextLimitRequest(self)
        self._limit_key: tuple | None = None
        self._limit_time = 0.0
        self._limit_info: tuple | None = None  # (working limit | None, model loaded, maximum) for _limit_key
        self._scale: dict[tuple, float] = {}  # (url, model) -> correction of our token estimate from the server's measurements
        self._last_usage: dict[int, int] = {}  # chat_id -> tokens in the last request counted by the server
        self.limit_req.succeeded.connect(self._on_limit)
        self.limit_req.failed.connect(self._on_limit_failed)
        self.files_panel.selection_changed.connect(self._on_selection_changed)
        self.files_panel.usage_changed.connect(self.chat_view.meter.set_usage)
        self.tools_panel = self.context.tools_panel
        self.tools_panel.main_profile = self._current_profile
        self.broker = PermissionBroker(self)
        self.tools_panel.selection_changed.connect(self._on_tools_changed)
        self.tools_panel.catalog_changed.connect(self._refresh_context_info)

        self.chat_list.new_requested.connect(self.new_chat)
        self.chat_list.new_in_project.connect(self.new_chat)
        self.chat_list.theme_requested.connect(themes.apply)
        self.chat_list.chat_selected.connect(self.open_chat)
        self.chat_list.chat_renamed.connect(self.on_renamed)
        self.chat_list.chat_deleted.connect(self.on_chat_deleted)
        self.chat_list.mode_changed.connect(self._on_mode_changed)
        self.chat_view.message_submitted.connect(self.on_submit)
        self.chat_view.stop_requested.connect(self.stop_stream)
        self.chat_view.request_view_requested.connect(self.show_request)
        self.chat_view.browser_requested.connect(self.open_browser)
        self.chat_view.rewind_requested.connect(self.rewind_to)
        self.chat_view.fork_requested.connect(self.fork_from)
        self.chat_view.compact_requested.connect(self.compact_chat)
        self.selector.user_changed.connect(self._remember_choice)
        self.selector.profiles_changed.connect(self._refresh_lock)

        self.context.backup_menu.restart_requested.connect(self.restart)
        self.context.backup_menu.status.connect(self.chat_view.status.setText)

        self.telegram = TelegramBridge(self)
        self.time_view.set_tool_states(self.tools_panel.states)
        self.tools_panel.catalog_changed.connect(lambda: self.time_view.set_tool_states(self.tools_panel.states))
        self.selector.profiles_changed.connect(self.time_view.reload_profiles)
        self.time_view.open_chat_requested.connect(self.show_chat)
        self.scheduler = Scheduler(self)
        QTimer.singleShot(0, self.context.telegram_panel.autostart_if_set)

        # without this a new chat after a restart got the first profile by name, not the one used last
        self.selector.select(db.get_setting(LAST_PROFILE_KEY))  # a deleted profile is ignored by select()
        self._free_choice = self.selector.profile.currentText() or None
        self.chat_list.reload()
        first = self.chat_list.list.item(0)
        if first is not None:
            self.chat_list.list.setCurrentItem(first)
        else:
            self.open_chat(None)

    # --- the middle panel: Chats / Time ---

    def _on_mode_changed(self, mode: str):
        self.center.setCurrentWidget(self.time_view if mode == MODE_TIME else self.chat_view)

    # --- chats ---

    def new_chat(self, project_id: int | None = None):
        """A new chat in the general list, or inside a project."""
        # files and tools chosen before the first chat is created move into it (the draft starts from the
        # default tool set too); otherwise a chat starts with no files and the default tool set
        draft = self.files_panel.selection.copy() if self.chat_id is None else Selection()
        tools = set(self.tools_panel.enabled) if self.chat_id is None else self.tools_panel.default_tool_ids()
        agents = set(self.tools_panel.agents) if self.chat_id is None else set()
        chat_id = db.create_chat(project_id=project_id if isinstance(project_id, int) else None)
        if not draft.is_empty():
            db.save_chat_context(chat_id, draft.include, draft.exclude)
        if tools:
            db.save_chat_tools(chat_id, tools)
        if agents:
            db.save_chat_agents(chat_id, agents)
        self.chat_list.reload(select_id=chat_id)
        self.open_chat(chat_id)

    def open_chat(self, chat_id: int | None, show: bool = True):
        """Load a chat into the dialog; show=False keeps the Time view if it is shown (a scheduled task's run)."""
        if show:
            self.chat_list.set_mode(MODE_CHATS)  # opening a chat (a click, New chat, Telegram, a fork) shows it
        self.chat_id = chat_id
        chat = db.get_chat(chat_id) if chat_id is not None else None
        if chat is None:
            self.chat_id = None
            self.chat_view.set_title("Dialog")
            self.chat_view.set_messages([])
            self.files_panel.set_selection(Selection())
            self.tools_panel.set_enabled(self.tools_panel.default_tool_ids())
            self.tools_panel.set_agents(set())
        else:
            self.chat_view.set_title(chat["title"])
            self.chat_view.set_messages(db.list_messages(chat_id))
            self.files_panel.set_selection(Selection(*db.load_chat_context(chat_id)))
            self.tools_panel.set_enabled(db.load_chat_tools(chat_id))
            self.tools_panel.set_agents(db.load_chat_agents(chat_id))
            if self.stream and self.stream["chat_id"] == chat_id:
                self.chat_view.begin_live(self.stream["reasoning"], self.stream["content"])
        self._refresh_lock()
        self._update_status()

    def show_chat(self, chat_id: int, show: bool = True):
        """Select and open a chat in the window (a message from Telegram, a scheduled task, a result in the Time view)."""
        if show:
            self.chat_list.set_mode(MODE_CHATS)  # also when it is already the current chat
        self.chat_list.reload(select_id=chat_id)
        if chat_id != self.chat_id:
            self.open_chat(chat_id, show=show)

    def _on_selection_changed(self):
        if self.chat_id is not None:
            sel = self.files_panel.selection
            db.save_chat_context(self.chat_id, sel.include, sel.exclude)

    def _on_tools_changed(self):
        if self.chat_id is not None:
            db.save_chat_tools(self.chat_id, self.tools_panel.enabled)
            db.save_chat_agents(self.chat_id, self.tools_panel.agents)
        self._refresh_context_info()

    def _tools_text(self, profile, catalog, agents=()) -> str:
        """The tool catalog, plus the memory block (if memory tools are enabled), the
        connected-hosts block (if any remote host tools are in the catalog) and the agents block."""
        if not catalog:
            return ""
        with closing(db.connect()) as conn:
            block = memory.prompt_block(profile["memory_rules"], [t.id for t in catalog.tools], memory.Memory(conn))
        parts = [catalog.text(), subagent.catalog_block(agents)]
        if block:
            parts.append(block)
        agent = getattr(self.tools_panel, "agent", None)
        if agent is not None and any(hosttools.is_host_server(t.server) for t in catalog.tools):
            host_servers = {t.server for t in catalog.tools if hosttools.is_host_server(t.server)}
            hosts = [(a["name"], a["os"]) for a in agent.connected()
                     if hosttools.server_name(a["name"]) in host_servers]
            agent_block = hosttools.prompt_block(hosts)
            if agent_block:
                parts.append(agent_block)
        return "\n\n".join(p for p in parts if p)

    # --- context size ---

    def _refresh_context_info(self, force: bool = False):
        """Updates the "whole request" estimate and the model's context limit under the file tree."""
        profile = self._current_profile()
        self.tools_panel.refresh_agents()  # the "model reload" warning depends on the chat's profile
        history = db.list_messages(self.chat_id) if self.chat_id is not None else []
        messages = build_messages(profile, history) if profile else [
            {"role": m["role"], "content": m["content"]} for m in history if m["content"]
        ]
        tokens = estimate_request_tokens(messages)
        self.files_panel.set_extra_tokens(tokens + self.tools_panel.prompt_tokens())
        self.files_panel.set_actual(self._last_usage.get(self.chat_id))

        conn = db.get_connection(profile["connection"]) if profile and profile["connection"] else None
        if conn is None:
            self._limit_key = None
            self._limit_info = None
            self.limit_req.cancel()
            self.files_panel.set_limit(None)
            self.files_panel.set_scale(1.0)
            return
        key = (conn["url"], profile["base_model"])
        self.files_panel.set_scale(self._scale.get(key, 1.0))
        if force or key != self._limit_key or time.monotonic() - self._limit_time > LIMIT_TTL:
            if key != self._limit_key:
                self._limit_info = None
            self._limit_key, self._limit_time = key, time.monotonic()
            self.limit_req.start(conn["url"], conn["api_key"], profile["base_model"])

    def _on_limit(self, info: tuple):
        self._limit_info = info
        self.files_panel.set_limit(info)

    def _on_limit_failed(self, _message: str):
        self._limit_info = None
        self.files_panel.set_limit(None)

    def _known_limit(self, conn, profile) -> int | None:
        """Working context of the loaded model, if it is known for exactly this connection + model pair."""
        if self._limit_info and self._limit_key == (conn["url"], profile["base_model"]):
            return self._limit_info[0] or None
        return None

    def _context_overflow(self, conn, profile, messages: list, tools: list | None) -> str:
        """The refusal text if the request with room for the reply does not fit into the model's context, otherwise an empty string."""
        limit = self._known_limit(conn, profile)
        if not limit:
            return ""
        scale = max(1.0, self._scale.get((conn["url"], profile["base_model"]), 1.0))  # the guard does not "learn downwards"
        estimated = int(estimate_request_tokens(messages, tools) * scale * CONTEXT_SAFETY)
        reserve = min(profile["max_tokens"], limit // 4)
        if estimated + reserve <= limit:
            return ""
        return (f"The request ≈{_fmt(estimated)} tok. and a reply of up to {_fmt(reserve)} do not fit into the model's context "
                f"({_fmt(limit)}). Uncheck files, start a new chat or increase the context in LM Studio.")

    def _on_usage(self, stream_id: int, prompt_tokens: int, _completion: int, raw_estimate: int):
        """The real token count from the server: show it and correct the estimate for this model."""
        s = self.stream
        if not s or s["id"] != stream_id:
            return
        self._last_usage[s["chat_id"]] = prompt_tokens
        if raw_estimate >= MIN_TOKENS_TO_CALIBRATE and prompt_tokens > 0:
            old = self._scale.get(s["key"], 1.0)
            new = min(SCALE_MAX, max(SCALE_MIN, 0.5 * old + 0.5 * prompt_tokens / raw_estimate))
            self._scale[s["key"]] = new
            s["thread"].scale = max(1.0, new)  # the next rounds are checked with the correction, but never softer than the base estimate
        if s["chat_id"] == self.chat_id:
            self.files_panel.set_scale(self._scale.get(s["key"], 1.0))
            self.files_panel.set_actual(prompt_tokens)

    # --- time machine ---

    def _time_machine_message(self, message_id: int):
        """The user message of the current chat, or None (with the reason in the status) if it cannot be used now."""
        m = db.get_message(message_id)
        if m is None or m["chat_id"] != self.chat_id or m["role"] != "user":
            self.chat_view.set_status("This message is no longer in the chat")
            return None
        return m

    def rewind_to(self, message_id: int):
        """Return to this point: the message and everything after it leave the chat, the message goes into the input."""
        if self.stream and self.stream["chat_id"] == self.chat_id:
            self.chat_view.set_status("Stop the reply first")
            return
        if self.compaction and self.compaction.chat_id == self.chat_id:
            self.chat_view.set_status("Wait for the compaction to finish or stop it")
            return
        m = self._time_machine_message(message_id)
        if m is None:
            return
        db.rewind_chat(self.chat_id, message_id)
        self.last_requests.pop(self.chat_id, None)
        self._last_usage.pop(self.chat_id, None)
        self.chat_view.set_messages(db.list_messages(self.chat_id))
        self.chat_view.restore_input(m["content"], images.decode_paths(m["images"]))
        self._update_status()
        self._refresh_context_info()
        self.chat_list.reload(select_id=self.chat_id)

    def fork_from(self, message_id: int):
        """Fork from here: a copy of the chat up to this message (not included) opens, the message goes into its input.
        The original chat is not changed (a reply running in it goes on)."""
        m = self._time_machine_message(message_id)
        if m is None:
            return
        fork_id = db.fork_chat(self.chat_id, message_id)
        self.chat_list.reload(select_id=fork_id)
        if self.chat_id != fork_id:
            self.open_chat(fork_id)
        self.chat_view.restore_input(m["content"], images.decode_paths(m["images"]))

    def on_renamed(self, chat_id: int, title: str):
        if chat_id == self.chat_id:
            self.chat_view.set_title(title)

    def on_chat_deleted(self, chat_id: int):
        if self.compaction and self.compaction.chat_id == chat_id:
            self._end_compaction()
        if self.stream and self.stream["chat_id"] == chat_id:
            self._cancel_stream()
            self.stream = None
            self.chat_view.set_busy(False)

    # --- chat profile ---

    def _remember_choice(self, name: str):
        self._free_choice = name
        db.set_setting(LAST_PROFILE_KEY, name)
        self._refresh_context_info()

    def _current_profile(self):
        """The chat's profile: the locked one, otherwise the one chosen on the Model tab."""
        profile = self._bound_profile()
        if profile is None and self.selector.profile.currentText():
            profile = db.get_profile(self.selector.profile.currentText())
        return profile

    def _bound_profile(self):
        """The profile locked to the current chat, if it still exists."""
        chat = db.get_chat(self.chat_id) if self.chat_id is not None else None
        if chat and chat["profile"]:
            return db.get_profile(chat["profile"])
        return None

    def _refresh_lock(self):
        bound = self._bound_profile()
        if bound is not None:
            self.selector.select(bound["name"])
            self.selector.set_locked(True, LOCK_NOTE)
        else:
            self.selector.set_locked(False)
            if self._free_choice:
                self.selector.select(self._free_choice)
        self._refresh_context_info()

    def _update_status(self):
        if self.compaction:
            if self.compaction.chat_id != self.chat_id:
                self.chat_view.set_status("Another chat is being compacted…")
            else:
                self.chat_view.set_status("Compacting the chat…")
            return
        if self.stream:
            if self.stream["chat_id"] != self.chat_id:
                self.chat_view.set_status("A reply is in progress in another chat…")
                return
            parts = ["Generating…"]
            if self.stream["files"]:
                parts.append(f"files: {self.stream['files']}")
            if self.stream["skipped"]:
                parts.append(f"skipped: {self.stream['skipped']}")
            if self.stream["rounds"]:
                parts.append(f"tool calls: {self.stream['rounds']}")
            self.chat_view.set_status(" · ".join(parts))
            return
        bound = self._bound_profile()
        self.chat_view.set_status(f"{bound['name']} · {bound['base_model']}" if bound else "")

    # --- sending and streaming ---

    def on_submit(self, text: str):
        self.submit(text, list(self.chat_view.pending))

    def _refuse(self, text: str) -> str:
        self.chat_view.set_status(text)
        return text

    def _telegram_policy(self, tool) -> str:
        """Calls from Telegram never wait for the confirmation window: "ask" runs, "deny" stays blocked."""
        policy = self.tools_panel.policy_for(tool)
        return "auto" if policy == "ask" else policy

    def submit(self, text: str, picked: list, telegram: int | None = None, scheduled: int | None = None) -> str:
        """Sends a message to the current chat and starts the reply; returns the reason if it was not sent.

        telegram: the Telegram chat the message came from: the input field is left alone, confirmations are
        approved automatically and the reply goes back there (TelegramBridge.finished).
        scheduled: the id of the scheduled task this run is for: the same, the end goes to Scheduler.finished."""
        unattended = telegram is not None or scheduled is not None
        if self.stream:
            return "A reply is already in progress"
        if self.compaction:
            return self._refuse("A chat is being compacted: wait for it or press Stop")
        profile = self._bound_profile()
        if profile is None:
            name = self.selector.profile.currentText()
            profile = db.get_profile(name) if name else None
        if profile is None:
            return self._refuse("Choose a model on the Model tab")
        conn = db.get_connection(profile["connection"]) if profile["connection"] else None
        if conn is None:
            return self._refuse(f"Profile \"{profile['name']}\" has no connection. Choose one in Model Builder.")
        bundle = self.files_panel.load_bundle()
        if bundle.truncated:
            return self._refuse("Too many files or too much content selected. Reduce the selection on the Files tab.")

        enabled = self.tools_panel.enabled_tools()
        agents = self.tools_panel.enabled_agents()
        catalog = Catalog(enabled) if enabled or agents else None
        meta = (META_TOOLS + [DELEGATE_TOOL] if agents else META_TOOLS) if catalog else None
        # Context overflow guard: before writing anything to the history, check that the request fits
        known_history = db.list_messages(self.chat_id) if self.chat_id is not None else []
        candidate = build_messages(profile, known_history, bundle.files, self._tools_text(profile, catalog, agents))
        candidate.append({"role": "user", "content": images.user_content(text, picked)})
        overflow = self._context_overflow(conn, profile, candidate, meta)
        if overflow:
            return self._refuse(overflow)

        if self.chat_id is None:
            self.new_chat()
        chat = db.get_chat(self.chat_id)
        if db.is_default_title(chat["title"]):
            title = " ".join((text or "Image").split())[:TITLE_MAX]
            db.rename_chat(self.chat_id, title)
            self.chat_view.set_title(title)
        if chat["profile"] != profile["name"]:
            db.set_chat_profile(self.chat_id, profile["name"])
        message_id = db.add_message(self.chat_id, "user", text, images=images.encode_paths(picked))
        if not unattended:
            self.chat_view.input.clear()
            self.chat_view.clear_pending()
        self.chat_view.append_message("user", text, image_paths=picked, message_id=message_id)

        policy = self._telegram_policy if unattended else self.tools_panel.effective_policy
        router = ToolRouter(self.tools_panel.router_manager, catalog, policy_for=policy) if catalog else None
        messages = build_messages(
            profile, db.list_messages(self.chat_id), bundle.files, self._tools_text(profile, catalog, agents)
        )
        key = (conn["url"], profile["base_model"])
        self._stream_seq += 1
        thread = ChatStreamer(
            self._stream_seq, conn["url"], conn["api_key"], profile["base_model"],
            messages, profile["temperature"], profile["max_tokens"],
            tools=meta, router=router, max_steps=profile["max_steps"],
            context_limit=self._known_limit(conn, profile), scale=max(1.0, self._scale.get(key, 1.0)),
            prepare=self._image_preparer(conn, profile) if images.has_placeholders(messages) else None,
        )
        if router is not None:
            router.confirm = lambda tool_id, args, cancel=thread.cancel_event: self.broker.ask(tool_id, args, cancel)
            router.before_call = self._ssh_gate(thread.cancel_event, unattended)
            if agents:
                router.delegate = self._delegator(thread, Catalog(enabled) if enabled else None, agents, policy,
                                                  router.before_call)
        self.last_requests[self.chat_id] = {
            "url": conn["url"], "model": profile["base_model"], "temperature": profile["temperature"],
            "max_tokens": profile["max_tokens"], "messages": messages,
            "tools": [t["function"]["name"] for t in meta] if meta else [],
        }
        thread.progress.connect(self._on_progress)
        thread.delta.connect(self._on_delta)
        thread.tool_running.connect(self._on_tool_running)
        thread.tool_round.connect(self._on_tool_round)
        thread.usage.connect(self._on_usage)
        thread.failed.connect(self._on_stream_failed)
        thread.completed.connect(self._on_stream_completed)
        thread.finished.connect(self._reap_threads)
        self._reap_threads()
        self.stream = {
            "id": self._stream_seq, "chat_id": self.chat_id, "thread": thread,
            "content": "", "reasoning": "", "notice": "", "rounds": 0, "key": key,
            "files": len(bundle.files), "skipped": len(bundle.skipped), "telegram": telegram,
            "scheduled": scheduled,
        }
        self._threads.add(thread)
        self.chat_view.begin_live()
        self.chat_view.set_busy(True)
        self._refresh_lock()
        self._update_status()
        self.chat_list.reload(select_id=self.chat_id)
        thread.start()
        return ""

    def _ssh_gate(self, cancel: threading.Event, unattended: bool):
        """ToolRouter.before_call: before ssh_connect the app checks the server's host key and asks for a password in
        its own window (core.ssh.gate); unattended runs (Telegram, the scheduler) get no window."""
        def before_call(tool, arguments):
            if tool.server != "toolbox" or tool.name != "ssh_connect":
                return "", False, False
            ask = None if unattended else (lambda info: self.broker.ask_ssh(info, cancel))
            return ssh.gate(ssh.Store(db.DB_PATH), ssh.known_hosts_for(db.DB_PATH), arguments, ask)
        return before_call

    def _delegator(self, thread: ChatStreamer, catalog: Catalog | None, agents: list, policy=None, before_call=None):
        """delegate(agent, task) for this reply: runs in the reply thread, waits for the subagent and returns its result.

        The subagent gets the chat's tools and permissions (auto-approve included), the same Stop button, and asks for
        confirmations in the same window with its name; it has no delegate itself."""
        names = ", ".join(p["name"] for p in agents)
        sid = thread.stream_id

        def delegate(name: str, task: str) -> tuple[str, bool]:
            profile = subagent.find_agent(agents, name)
            if profile is None:
                return f"there is no agent \"{name}\". Agents: {names}.", True
            profile = db.get_profile(profile["name"]) or profile  # the profile may have been edited since the reply started
            setup = subagent.Setup(
                manager=self.tools_panel.router_manager, catalog=catalog, policy_for=policy or self.tools_panel.effective_policy,
                confirm=lambda who, tool_id, args: self.broker.ask(tool_id, args, thread.cancel_event, who=who),
                before_call=before_call,
                tools_text=lambda p: self._tools_text(p, catalog), cancel=thread.cancel_event,
                progress=lambda text: thread.progress.emit(sid, text),
            )
            conn = db.get_connection(profile["connection"]) if profile["connection"] else None
            return subagent.run(profile, conn, task, setup)
        return delegate

    def _on_progress(self, stream_id: int, text: str):
        s = self.stream
        if s and s["id"] == stream_id and s["chat_id"] == self.chat_id:
            self.chat_view.set_status(text)

    @staticmethod
    def _image_preparer(conn, profile):
        """Preparing pictures in the reply thread: a vision model gets the images themselves, the others get a description."""
        url, key, model = conn["url"], conn["api_key"], profile["base_model"]

        def prepare(messages: list, notify) -> list:
            if llm.model_type(url, key, model) != "llm":  # vlm or an unknown server: send the pictures as they are
                return images.to_data_urls(messages)
            try:
                cfg = vision.load_config(db.DB_PATH)
            except vision.VisionError as e:
                raise llm.LLMError(f"Model \"{model}\" cannot see images, and there is no model to describe them: {e}") from None
            notify(f"The model cannot see images: describing them with \"{cfg.model}\"")

            def describe(path):
                try:
                    return vision.describe_cached(cfg, path)
                except vision.VisionError as e:
                    raise llm.LLMError(str(e)) from None
            return images.to_descriptions(messages, describe)
        return prepare

    def _on_delta(self, stream_id: int, kind: str, text: str):
        if not self.stream or self.stream["id"] != stream_id:
            return
        if kind == "notice":
            s = self.stream
            s["notice"] = f"{s['notice']} · {text}" if s["notice"] else text
            if s["chat_id"] == self.chat_id:
                self.chat_view.set_status(s["notice"])
            return
        self.stream["reasoning" if kind == "reasoning" else "content"] += text
        if self.stream["chat_id"] == self.chat_id:
            self.chat_view.append_delta(kind, text)

    def _on_tool_running(self, stream_id: int, name: str, arguments: str):
        s = self.stream
        if s and s["id"] == stream_id and s["chat_id"] == self.chat_id:
            self.chat_view.set_status(f"Tool: {describe_call(name, arguments)}")

    def _on_tool_round(self, stream_id: int, assistant: dict, results: list):
        """A "model called tools and got the results" round is saved as a whole and shown in the chat."""
        s = self.stream
        if not s or s["id"] != stream_id or db.get_chat(s["chat_id"]) is None:
            return
        labels = {
            c["id"]: result_label(c["function"]["name"], c["function"]["arguments"]) for c in assistant["tool_calls"]
        }
        rows = [{"role": "assistant", "content": assistant["content"], "reasoning": assistant["reasoning"],
                 "tool_calls": json.dumps(assistant["tool_calls"], ensure_ascii=False)}]
        rows += [
            {"role": "tool", "content": r["content"], "tool_call_id": r["tool_call_id"],
             "tool_name": labels.get(r["tool_call_id"], r["name"]),
             "agent_log": getattr(r["content"], "agent_log", "")}  # a subagent's work (delegate), not sent to the model
            for r in results
        ]
        db.add_messages(s["chat_id"], rows)
        if s.get("telegram") is not None:  # a generated picture goes to Telegram right away
            for r in results:
                path = imagegen.result_path(str(r["content"]))
                if path:
                    self.telegram.photo(s["telegram"], path)
        s["content"] = s["reasoning"] = ""  # the next part of the reply accumulates from here
        s["rounds"] += 1
        if s["chat_id"] == self.chat_id:
            self.chat_view.set_messages(db.list_messages(s["chat_id"]))
            self.chat_view.begin_live()
            self._update_status()
        self._refresh_context_info()

    def _on_stream_failed(self, stream_id: int, message: str):
        self._finish(stream_id, error=message)

    def _on_stream_completed(self, stream_id: int):
        self._finish(stream_id)

    def _reap_threads(self):
        """Forget finished threads (only once the OS thread has actually ended)."""
        self._threads = {t for t in self._threads if not t.isFinished()}

    def show_request(self):
        RequestDialog(self, self.last_requests.get(self.chat_id)).exec()

    def open_browser(self):
        """The 🌐 button: brings the browser window forward, starting it first if needed (in a thread: Chromium's
        first start takes a few seconds)."""
        from core.browser import client
        self.chat_view.set_status("Opening the browser…")
        data_dir, db_path = db.DB_PATH.parent, db.DB_PATH

        def run():
            try:
                client.call(data_dir, "show", db_path=db_path, agent=False)
            except client.BrowserError as e:
                diag.note(f"[browser] {e}")
        threading.Thread(target=run, daemon=True, name="open-browser").start()
        QTimer.singleShot(3000, lambda: self.chat_view.set_status("") if not self.stream else None)

    def stop_stream(self):
        if self.compaction:
            self._end_compaction("Compaction stopped")
            return
        if self.stream:
            self._finish(self.stream["id"], stopped=True)

    # --- compaction ---

    @property
    def busy(self) -> bool:
        """A reply or a compaction is running (one at a time)."""
        return bool(self.stream or self.compaction)

    def compact_chat(self):
        """The Compact button: the chat's model summarizes everything but the last turns (core/compact.py)."""
        if self.stream:
            self.chat_view.set_status("Wait for the reply to finish or stop it")
            return
        if self.compaction or self.chat_id is None:
            return
        p = compact.plan(db.list_messages(self.chat_id))
        if p is None:
            self.chat_view.set_status("Nothing to compact yet")
            return
        profile = self._current_profile()
        if profile is None:
            self.chat_view.set_status("Choose a model on the Model tab")
            return
        conn = db.get_connection(profile["connection"]) if profile["connection"] else None
        if conn is None:
            self.chat_view.set_status(f"Profile \"{profile['name']}\" has no connection. Choose one in Model Builder.")
            return
        key = (conn["url"], profile["base_model"])
        thread = CompactThread(self.chat_id, p, conn["url"], conn["api_key"], profile["base_model"],
                               profile["temperature"], profile["max_tokens"],
                               context_limit=self._known_limit(conn, profile), scale=self._scale.get(key, 1.0))
        thread.progress.connect(self._on_compact_progress)
        thread.succeeded.connect(lambda cid, summary, t=thread: self._on_compacted(t, cid, summary))
        thread.failed.connect(lambda cid, message, t=thread: self._on_compact_failed(t, cid, message))
        thread.finished.connect(self._reap_compactions)
        self._reap_compactions()
        self.compaction = thread
        self._compact_threads.add(thread)
        self.chat_view.set_busy(True)
        self._update_status()
        diag.note(f"[compact] chat {self.chat_id}: {len(p.rows)} rows to summarize, keep {p.keep}")
        thread.start()

    def _reap_compactions(self):
        self._compact_threads = {t for t in self._compact_threads if not t.isFinished()}

    def _on_compact_progress(self, chat_id: int, text: str):
        if self.compaction and self.compaction.chat_id == chat_id == self.chat_id:
            self.chat_view.set_status(text)

    def _end_compaction(self, status: str = ""):
        """Stops the running compaction (its late result is ignored) and gives the controls back."""
        thread, self.compaction = self.compaction, None
        if thread is not None:
            thread.cancel()
        self.chat_view.set_busy(False)
        self._update_status()
        if status:
            self.chat_view.set_status(status)

    def _on_compact_failed(self, thread: CompactThread, _chat_id: int, message: str):
        if thread is not self.compaction:  # stopped already, or an old run
            return
        self._end_compaction(f"Compaction failed: {message}" if message else "Compaction stopped")

    def _on_compacted(self, thread: CompactThread, chat_id: int, summary: str):
        if thread is not self.compaction:  # stopped already, or an old run
            return
        new_id = db.add_compaction(chat_id, summary, thread.plan.keep, thread.plan.last_id)
        self._end_compaction()
        if new_id is None:
            self.chat_view.set_status("The chat changed while compacting: nothing was saved, press Compact again")
            return
        diag.note(f"[compact] chat {chat_id}: summary {len(summary)} chars saved")
        self._last_usage.pop(chat_id, None)  # the server's count was for the old, longer request
        if chat_id == self.chat_id:
            self.chat_view.set_messages(db.list_messages(chat_id))
            self._refresh_context_info()
            self.chat_view.set_status("Chat compacted: the model now gets the summary and the last messages")
        self.chat_list.reload()

    def _cancel_stream(self):
        if self.stream:
            self.stream["thread"].cancel()

    def _finish(self, stream_id: int, error: str | None = None, stopped: bool = False):
        """Finishes generation: saves what has arrived and updates the interface."""
        s = self.stream
        if not s or s["id"] != stream_id:
            return
        s["thread"].cancel()
        self.stream = None
        looped = agent_loop.LOOP_NOTICE in s["notice"]
        if looped:  # the agent loop stopped a degenerate repetition: save the text without the repeated tail
            s["content"], s["reasoning"] = agent_loop.trim_repetition(s["content"]), agent_loop.trim_repetition(s["reasoning"])
        has_text = bool(s["content"] or s["reasoning"])
        # a reply that arrived as reasoning: save it as the answer, otherwise it would disappear from the model's history
        promoted = not error and not stopped and llm.answer_in_reasoning(s["content"], s["reasoning"], s["notice"])
        if promoted:
            s["content"], s["reasoning"] = s["reasoning"].strip(), ""
        if has_text and db.get_chat(s["chat_id"]) is not None:
            db.add_message(s["chat_id"], "assistant", s["content"], s["reasoning"])
        if s["chat_id"] == self.chat_id:
            self.chat_view.end_live(keep=has_text)
            if (promoted or looped) and db.get_chat(s["chat_id"]) is not None:
                self.chat_view.set_messages(db.list_messages(s["chat_id"]))
        # an error, a stop or an empty reply stays in the history as a "System" line (it is not sent to the model)
        if error:
            note = error
        elif stopped:
            note = "Stopped"
        elif not has_text:
            note = "The model returned an empty reply" + (f" ({s['notice']})" if s["notice"] else "")
        else:
            note = ""
        if note and db.get_chat(s["chat_id"]) is not None:
            db.add_message(s["chat_id"], "system", note)
            if s["chat_id"] == self.chat_id:
                self.chat_view.append_message("system", note)
        if s.get("telegram") is not None:
            self.telegram.finished(s["telegram"], s["content"], note)
        if s.get("scheduled") is not None:
            self.scheduler.finished(s["scheduled"], s["content"], note, stopped)
        self.chat_view.set_busy(False)
        self._update_status()
        self._refresh_context_info()
        if error:
            self.chat_view.set_status(error)
        elif stopped:
            self.chat_view.set_status("Stopped")
        elif s.get("notice") and s["chat_id"] == self.chat_id:
            self.chat_view.set_status(s["notice"])
        self.chat_list.reload()

    def restart(self):
        """Start a new copy of the program and close this one (a staged import is applied by the new copy's start,
        which waits until this process lets go of the data folder)."""
        app_py = Path(__file__).resolve().parents[1] / "app.py"
        if not self.start_detached(sys.executable, [str(app_py)], str(app_py.parent)):
            self.chat_view.status.setText("Could not start the program again: start it by hand to finish the import.")
        self.close()

    @staticmethod
    def start_detached(program: str, args: list, cwd: str) -> bool:
        return QProcess.startDetached(program, args, cwd)[0]

    def closeEvent(self, event):
        self._cancel_stream()
        if self.compaction:
            self.compaction.cancel()
        for t in list(self._compact_threads):
            t.wait(3000)
        for t in list(self._threads):
            if not t.wait(3000):
                t.terminate()
                t.wait(1000)
        self.context.shutdown()
        self.limit_req.wait()
        super().closeEvent(event)
