import json
from html import escape

import os
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap, QTextBlockFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTextEdit, QPlainTextEdit, QPushButton, QLabel, QCheckBox, QFileDialog,
    QSizePolicy, QDialog, QTextBrowser,
)

from core import imagegen, images, markers, subagent
from core.context_builder import COMPACT_ROLE
from core.richtext import render_markdown
from core.vision import IMAGE_EXTENSIONS
from core.tools import describe_call
from ui import themes
from ui.context_meter import ContextMeter

ROLE_LABELS = {"user": "You", "assistant": "Model", "system": "System"}
TOOL_RESULT_PREVIEW = 600  # how many characters of a tool result to show in the chat
RENDER_INTERVAL_MS = 60  # while streaming, redraw no more often than this
STICK_QUIET_MS = 400     # how many ms the scroll range must stop growing before the bottom edge is released
THUMB_WIDTH = 180        # thumbnail width of a picture in the chat history
GENERATED_WIDTH = 320    # width of a picture drawn by image_generate
SCREENSHOT_WIDTH = 400   # width of a browser screenshot under its tool result
PREVIEW_SIZE = 56        # size of an attached picture's preview above the input field
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.gif *.bmp *.webp);;All files (*)"
AGENT_LOG_HREF = "agentlog:"  # link under a delegate result: opens the subagent's work (followed by the block index)
TIME_MACHINE_HREF = "timemachine:"  # clock under a user message: return / fork from it (followed by the message id)
TIME_MACHINE_ICON = "🕒"
SUMMARY_HREF = "compactsummary:"  # link on a compaction line: opens the summary (followed by the block index)


def _image_files(mime) -> list[str]:
    """Picture paths from dragged or pasted files."""
    return [u.toLocalFile() for u in mime.urls()
            if u.isLocalFile() and os.path.splitext(u.toLocalFile())[1].lower() in IMAGE_EXTENSIONS]


class _Input(QPlainTextEdit):
    """Enter sends, Shift+Enter starts a new line."""

    submit = Signal()
    media = Signal(object)  # QMimeData with a picture or picture files (Ctrl+V paste, drag and drop)

    def canInsertFromMimeData(self, source):
        return source.hasImage() or bool(_image_files(source)) or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if source.hasImage() or _image_files(source):
            self.media.emit(source)  # the handler runs immediately: QMimeData lives only during the paste
            return
        super().insertFromMimeData(source)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and not e.modifiers() & Qt.ShiftModifier:
            self.submit.emit()
            return
        super().keyPressEvent(e)


class _ElidedLabel(QLabel):
    """One-line status that never sets the panel's width: a long text is drawn cut with "…", the whole text is in the
    tooltip and in text(). Without this a long "Tool: …" status widened the dialog panel during generation."""

    def __init__(self, text: str = ""):
        super().__init__()
        self._full = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)  # the layout does not ask the text's width
        self.setMinimumWidth(1)
        self.setText(text)

    def text(self) -> str:
        return self._full

    def setText(self, text: str):
        self._full = text
        self.setToolTip(text)
        self._show()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._show()

    def _show(self):
        width = self.contentsRect().width()
        shown = self.fontMetrics().elidedText(self._full.replace("\n", " "), Qt.ElideRight, width) \
            if width > 1 else self._full
        if shown != super().text():
            super().setText(shown)


def _text_html(text: str) -> str:
    return escape(text).replace("\n", "<br>")


class ChatView(QWidget):
    message_submitted = Signal(str)
    stop_requested = Signal()
    request_view_requested = Signal()
    browser_requested = Signal()
    rewind_requested = Signal(int)  # message id: return the chat to this user message
    fork_requested = Signal(int)    # message id: copy the chat up to this user message into a new one
    compact_requested = Signal()

    def __init__(self):
        super().__init__()
        self._blocks: list[dict] = []  # {role, content, reasoning, live, images}
        self.pending: list[str] = []   # paths of attached pictures not sent yet
        self._dirty = False
        self._live_pos: int | None = None  # document position where the live block starts
        self._first_format_cache: dict[str, QTextBlockFormat] = {}
        # Qt lays out a long document in parts, and the scroll range keeps growing after loading.
        # While it grows, the bottom edge is held; the user interrupts this with the wheel, mouse or a key.
        self._stick_bottom = False

        layout = QVBoxLayout(self)
        self.title = _ElidedLabel("Dialog")  # a long chat title is cut with "…", it does not widen the dialog panel
        self.title.setObjectName("title")
        self.compact_btn = QPushButton("Compact")
        self.compact_btn.setToolTip("Summarize the older part of this chat with the chat's model: the model then gets "
                                    "the summary and the last messages instead of the whole history. "
                                    "The messages stay visible here.")
        self.show_reasoning = QCheckBox("Reasoning")
        self.show_reasoning.setChecked(True)
        self.request_btn = QPushButton("Request")
        self.request_btn.setToolTip("Show what was sent to the model in the last request (system prompt, history)")
        self.browser_btn = QPushButton("🌐")
        self.browser_btn.setToolTip("Open the browser window (the same browser the agent uses with the browser tools)")
        header = QHBoxLayout()
        header.addWidget(self.title, 1)
        header.addWidget(self.compact_btn)
        header.addWidget(self.show_reasoning)
        header.addWidget(self.request_btn)
        header.addWidget(self.browser_btn)

        self.history = QTextEdit()
        self.history.setReadOnly(True)
        self.history.document().setDefaultStyleSheet(themes.current().richtext_css())
        self.input = _Input()
        self.input.setPlaceholderText("Message... (Enter to send, Shift+Enter for a new line)")
        self.input.setFixedHeight(90)
        self.status = _ElidedLabel("")
        self.status.setObjectName("status")
        self.attach_btn = QPushButton("📎")
        self.attach_btn.setToolTip("Attach an image (you can also paste with Ctrl+V or drag it into the input field)")
        self.attach_btn.setFixedWidth(40)
        self.preview = QWidget()  # strip of attached picture previews
        self.preview_row = QHBoxLayout(self.preview)
        self.preview_row.setContentsMargins(0, 0, 0, 0)
        self.preview.hide()
        self.send_btn = QPushButton("Send")
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        row = QHBoxLayout()
        row.addWidget(self.attach_btn)
        row.addWidget(self.status, 1)
        row.addWidget(self.stop_btn)
        row.addWidget(self.send_btn)
        layout.addLayout(header)
        self.meter = ContextMeter()  # context fill, between the history's scroll bar and the panel divider
        history_row = QHBoxLayout()
        history_row.setSpacing(3)
        history_row.addWidget(self.history, 1)
        history_row.addWidget(self.meter)
        layout.addLayout(history_row, 1)
        layout.addWidget(self.preview)
        layout.addWidget(self.input)
        layout.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(RENDER_INTERVAL_MS)
        self._timer.timeout.connect(self._flush)

        self._stick_timer = QTimer(self)
        self._stick_timer.setSingleShot(True)
        self._stick_timer.setInterval(STICK_QUIET_MS)
        self._stick_timer.timeout.connect(lambda: setattr(self, "_stick_bottom", False))
        self.history.verticalScrollBar().rangeChanged.connect(self._on_range_changed)
        for source in (self.history, self.history.viewport(), self.history.verticalScrollBar()):
            source.installEventFilter(self)

        themes.bus.changed.connect(self._on_theme)
        self.send_btn.clicked.connect(self._submit)
        self.input.submit.connect(self._submit)
        self.input.media.connect(self.attach_from_mime)
        self.attach_btn.clicked.connect(self._choose_files)
        self.stop_btn.clicked.connect(self.stop_requested)
        self.request_btn.clicked.connect(self.request_view_requested)
        self.compact_btn.clicked.connect(self.compact_requested)
        self.browser_btn.clicked.connect(self.browser_requested)
        self.show_reasoning.toggled.connect(lambda _on: self._render())

    # --- scrolling ---

    def _on_range_changed(self, _low: int, high: int):
        if self._stick_bottom:
            self.history.verticalScrollBar().setValue(high)
            self._stick_timer.start()  # sticking ends once the range has stopped growing

    def eventFilter(self, obj, event):
        if self._stick_bottom and event.type() in (QEvent.Wheel, QEvent.MouseButtonPress, QEvent.KeyPress):
            self._stick_bottom = False  # the user took over scrolling
        if obj is self.history.viewport() and event.type() == QEvent.MouseButtonRelease:
            anchor = self.history.anchorAt(event.position().toPoint())
            if anchor.startswith(AGENT_LOG_HREF):
                self._show_agent_log(anchor[len(AGENT_LOG_HREF):])
            elif anchor.startswith(TIME_MACHINE_HREF):
                self._show_time_machine(anchor[len(TIME_MACHINE_HREF):])
            elif anchor.startswith(SUMMARY_HREF):
                self._show_summary(anchor[len(SUMMARY_HREF):])
        return super().eventFilter(obj, event)

    def _show_agent_log(self, index: str):
        """The course of a subagent's work (the "Agent's work" link under a delegate result)."""
        try:
            raw = self._blocks[int(index)].get("agent_log", "")
        except (ValueError, IndexError):
            return
        text = subagent.render_log(raw)
        if text:
            self._markdown_dialog("Agent's work", text)

    def _show_summary(self, index: str):
        """The summary of a compaction (the "Summary…" link on its line)."""
        try:
            block = self._blocks[int(index)]
        except (ValueError, IndexError):
            return
        if block["role"] == COMPACT_ROLE:
            self._markdown_dialog("Chat summary", block["content"])

    def _markdown_dialog(self, title: str, text: str):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(760, 560)
        layout = QVBoxLayout(dialog)
        view = QTextBrowser()
        view.document().setDefaultStyleSheet(themes.current().richtext_css())
        view.setHtml(render_markdown(text))
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        layout.addWidget(view, 1)
        layout.addWidget(close)
        dialog.exec()

    def _show_time_machine(self, message_id: str):
        """The window of the clock under a user message: Return to this point / Fork from here."""
        try:
            mid = int(message_id)
        except ValueError:
            return
        block = next((b for b in self._blocks if b.get("id") == mid), None)
        if block is None:
            return
        choice = TimeMachineDialog(self, block["content"], len(block.get("images") or [])).choose()
        if choice == TimeMachineDialog.REWIND:
            self.rewind_requested.emit(mid)
        elif choice == TimeMachineDialog.FORK:
            self.fork_requested.emit(mid)

    def restore_input(self, text: str, image_paths=()):
        """Puts a message back into the input field (the time machine): its text and the pictures still on disk."""
        self.input.setPlainText(text)
        self.input.moveCursor(QTextCursor.End)
        self.pending = [p for p in image_paths if os.path.exists(p)][:images.MAX_IMAGES_PER_MESSAGE]
        self._rebuild_preview()
        self.input.setFocus()

    # --- input ---

    def _submit(self):
        """Send. The owner clears the field (after its checks) so that input is not lost."""
        text = self.input.toPlainText().strip()
        if (text or self.pending) and self.send_btn.isEnabled():
            self.message_submitted.emit(text)

    # --- attached pictures ---

    def _choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Attach an image", "", IMAGE_FILTER)
        self.attach_files(paths)

    def attach_from_mime(self, mime):
        if mime.hasImage():
            image = mime.imageData()
            if isinstance(image, QImage) and not image.isNull():
                self.attach_image(image)
                return
        self.attach_files(_image_files(mime))

    def attach_files(self, paths):
        for path in paths:
            image = QImage(path)
            if image.isNull():
                self.set_status(f"Could not open the image: {os.path.basename(path)}")
                continue
            self.attach_image(image, jpeg=os.path.splitext(path)[1].lower() in (".jpg", ".jpeg"))

    def attach_image(self, image: QImage, jpeg: bool = False):
        """Saves the picture to data/images (shrinking a large one) and adds it to the attachments."""
        if len(self.pending) >= images.MAX_IMAGES_PER_MESSAGE:
            self.set_status(f"You can attach up to {images.MAX_IMAGES_PER_MESSAGE} images to one message")
            return
        if max(image.width(), image.height()) > images.MAX_SIDE:
            image = image.scaled(images.MAX_SIDE, images.MAX_SIDE, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        path = images.new_image_path(".jpg" if jpeg else ".png")
        if not image.save(str(path), "JPG" if jpeg else "PNG", 90 if jpeg else -1):
            self.set_status("Could not save the image to data/images")
            return
        self.pending.append(str(path))
        self._rebuild_preview()

    def remove_pending(self, path: str):
        if path in self.pending:
            self.pending.remove(path)
            self._rebuild_preview()

    def clear_pending(self):
        self.pending = []
        self._rebuild_preview()

    def _rebuild_preview(self):
        while self.preview_row.count():
            item = self.preview_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for path in self.pending:
            thumb = QLabel()
            thumb.setPixmap(QPixmap(path).scaled(QSize(PREVIEW_SIZE, PREVIEW_SIZE), Qt.KeepAspectRatio, Qt.SmoothTransformation))
            thumb.setToolTip(os.path.basename(path))
            remove = QPushButton("×")
            remove.setFixedSize(22, 22)
            remove.setToolTip("Remove the image")
            remove.clicked.connect(lambda _=False, p=path: self.remove_pending(p))
            self.preview_row.addWidget(thumb)
            self.preview_row.addWidget(remove)
        self.preview_row.addStretch(1)
        self.preview.setVisible(bool(self.pending))

    def set_busy(self, busy: bool):
        self.send_btn.setEnabled(not busy)
        self.compact_btn.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)

    def set_status(self, text: str):
        self.status.setText(text)

    def set_title(self, text: str):
        self.title.setText(text)

    # --- history ---

    def set_messages(self, messages):
        self._blocks = [self._block_from_row(m) for m in messages]
        self._render(scroll_to_end=True)

    @staticmethod
    def _block_from_row(m) -> dict:
        def get(key):
            try:
                return m[key] or ""
            except (KeyError, IndexError):
                return ""
        calls = get("tool_calls")
        return {
            "role": m["role"], "content": m["content"], "reasoning": get("reasoning"), "live": False,
            "tool_calls": json.loads(calls) if calls else [], "tool_name": get("tool_name"),
            "images": images.decode_paths(get("images")), "agent_log": get("agent_log"), "id": get("id") or None,
            "compact_keep": get("compact_keep") or 0,
        }

    def append_message(self, role: str, content: str, reasoning: str = "", image_paths=None, message_id=None):
        self._blocks.append({"role": role, "content": content, "reasoning": reasoning, "live": False,
                             "tool_calls": [], "tool_name": "", "images": list(image_paths or []), "id": message_id})
        self._render(scroll_to_end=True)

    def begin_live(self, reasoning: str = "", content: str = ""):
        """Starts the model's reply block, which grows as the stream comes in."""
        self._blocks.append({"role": "assistant", "content": content, "reasoning": reasoning, "live": True,
                             "tool_calls": [], "tool_name": ""})
        self._render(scroll_to_end=True)

    def append_delta(self, kind: str, text: str):
        if not self._blocks or not self._blocks[-1]["live"]:
            return
        key = "reasoning" if kind == "reasoning" else "content"
        self._blocks[-1][key] += text
        self._dirty = True
        if not self._timer.isActive():
            self._timer.start()

    def end_live(self, keep: bool = True):
        """Finishes the live block. keep=False removes it (if the reply is empty)."""
        self._timer.stop()
        self._dirty = False
        live = self._live_block()
        if live is None or self._live_pos is None:
            self._render()
            return
        if keep:
            self._render_live()  # show the last accumulated chunks
            live["live"] = False
        else:
            cursor = QTextCursor(self.history.document())
            cursor.setPosition(self._live_pos)
            cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
            cursor.removeSelectedText()
            self._blocks.pop()
        self._live_pos = None

    def _on_theme(self, theme):
        """Theme change: document styles and label colors in the history already shown."""
        self.history.document().setDefaultStyleSheet(theme.richtext_css())
        self._first_format_cache.clear()
        self._render()

    def _flush(self):
        if self._dirty:
            self._dirty = False
            self._render_live()

    def _block_html(self, b: dict, index: int = -1) -> str:
        if b["role"] == "tool":
            html = self._tool_result_html(b)
            if b.get("agent_log") and index >= 0:
                html += (f'<p><a href="{AGENT_LOG_HREF}{index}" style="color:{themes.current().tool}">'
                         "Agent's work…</a></p>")
            return html
        th = themes.current()
        if b["role"] == COMPACT_ROLE:
            return self._compact_html(b, index)
        color = {"user": th.user, "assistant": th.assistant}.get(b["role"], th.system)
        label = ROLE_LABELS.get(b["role"], b["role"])
        out = [f'<p style="margin-bottom:0"><b style="color:{color}">{escape(label)}</b></p>']
        if b["reasoning"] and self.show_reasoning.isChecked():
            out.append(
                f'<div style="color:{th.reasoning}"><i>Reasoning:</i>{self._md(b, "reasoning")}</div>'
            )
        if b["content"]:
            out.append(self._md(b, "content") if b["role"] == "assistant" else f"<p>{_text_html(b['content'])}</p>")
        elif b["live"] and not b["reasoning"]:
            out.append(f'<p style="color:{th.reasoning}">…</p>')
        if b.get("images"):
            out.append(self._images_html(b["images"]))
        for call in b["tool_calls"]:
            fn = call.get("function", {})
            out.append(
                f'<p style="color:{th.tool}">▸ {escape(describe_call(fn.get("name", "?"), fn.get("arguments", "")))}</p>'
            )
        if b["role"] == "user" and b.get("id"):
            out.append(f'<p style="margin-top:0"><a href="{TIME_MACHINE_HREF}{b["id"]}" '
                       f'style="color:{th.reasoning}; text-decoration:none">{TIME_MACHINE_ICON}</a></p>')
        return "".join(out)

    @staticmethod
    def _compact_html(b: dict, index: int) -> str:
        """The compaction line: from here on the model gets the summary instead of the messages above it."""
        th = themes.current()
        keep = int(b.get("compact_keep") or 0)
        kept = f", except the last {keep} message{'s' if keep != 1 else ''}," if keep else ""
        link = (f' <a href="{SUMMARY_HREF}{index}" style="color:{th.tool}">Summary…</a>' if index >= 0 else "")
        return (f'<p style="color:{th.system}"><b>━━ Chat compacted ━━</b><br>'
                f'<i style="color:{th.reasoning}">The messages above{escape(kept)} now reach the model only as a '
                f"summary.</i>{link}</p>")

    @staticmethod
    def _images_html(paths: list[str], width: int = THUMB_WIDTH) -> str:
        """Thumbnails of attached pictures (the file may have disappeared from disk: then a caption instead of the picture)."""
        parts = []
        for path in paths:
            if os.path.exists(path):
                parts.append(f'<img src="{Path(path).as_uri()}" width="{width}">')
            else:
                parts.append(f'<i style="color:{themes.current().reasoning}">[image {escape(os.path.basename(path))} not found]</i>')
        return "<p>" + "&nbsp;".join(parts) + "</p>"

    @staticmethod
    def _tool_result_html(b: dict) -> str:
        """A tool result: short and muted (the full text is visible in the Request window)."""
        text = b["content"]
        shown = text if len(text) <= TOOL_RESULT_PREVIEW else text[:TOOL_RESULT_PREVIEW].rstrip() + f"… ({len(text) - TOOL_RESULT_PREVIEW} more chars)"
        failed = markers.is_error(text)
        th = themes.current()
        color = th.tool_error if failed else th.reasoning
        picture = imagegen.result_path(text)  # an image_generate result: show the picture itself under the text
        extra = ChatView._images_html([picture], GENERATED_WIDTH) if picture else ""
        shots = images.tool_image_paths(text)  # a browser screenshot: what the agent saw
        if shots and not failed:
            extra += ChatView._images_html(shots[-1:], SCREENSHOT_WIDTH)
        return (f'<p style="color:{color}"><b>◂ {escape(b["tool_name"] or "result")}</b><br>'
                f'{_text_html(shown)}</p>{extra}')

    @staticmethod
    def _md(b: dict, field: str) -> str:
        """Markdown -> HTML. For finished messages the result is cached in the block."""
        text = b[field]
        if b["live"]:
            return render_markdown(text)
        cache = b.setdefault("_cache", {})
        hit = cache.get(field)
        if hit is None or hit[0] != text:
            hit = cache[field] = (text, render_markdown(text))
        return hit[1]

    def _live_block(self) -> dict | None:
        return self._blocks[-1] if self._blocks and self._blocks[-1]["live"] else None

    def _render(self, scroll_to_end: bool = False):
        """A full redraw. Needed for structural changes; while streaming only the live block is updated."""
        bar = self.history.verticalScrollBar()
        at_bottom = scroll_to_end or bar.value() >= bar.maximum() - 4
        old = bar.value()
        live = self._live_block()
        static = self._blocks[:-1] if live else self._blocks
        # Qt turns a trailing line break in the markup into an extra space at the end of the last paragraph
        self.history.setHtml("".join(self._block_html(b, i) for i, b in enumerate(static)).rstrip())
        self._live_pos = None
        if live is not None:
            cursor = QTextCursor(self.history.document())
            cursor.movePosition(QTextCursor.End)
            self._live_pos = cursor.position()
            self._set_live_html(self._block_html(live))
        bar.setValue(bar.maximum() if at_bottom else old)
        if scroll_to_end:
            self._stick_bottom = True
            self._stick_timer.start()

    def _set_live_html(self, html: str):
        """Replaces the live block's markup in place, leaving the rest of the document alone."""
        doc = self.history.document()
        cursor = QTextCursor(doc)
        cursor.setPosition(self._live_pos)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()
        if self._live_pos > 0:
            cursor.insertBlock()  # otherwise the first paragraph merges with the last paragraph of the previous block
        start = cursor.position()
        html = html.rstrip()
        cursor.insertHtml(html)
        # Qt gives the first inserted paragraph the format of the preceding block (margins are lost, for example
        # margin-bottom:0 of the "Model" label), so the format given in the markup itself is applied
        fmt_cursor = QTextCursor(doc)
        fmt_cursor.setPosition(start)
        fmt_cursor.setBlockFormat(self._first_block_format(html))

    def _first_block_format(self, html: str) -> QTextBlockFormat:
        """Block format of the markup's first paragraph (cached by the opening tag: it is always the same for blocks)."""
        tag = html[: html.index(">") + 1] if html.startswith("<") else ""
        fmt = self._first_format_cache.get(tag)
        if fmt is None:
            tmp = QTextDocument()
            tmp.setDefaultStyleSheet(themes.current().richtext_css())
            tmp.setHtml(f"{tag}x</p>" if tag.startswith("<p") else html)
            fmt = tmp.begin().blockFormat()
            fmt.setObjectIndex(-1)  # a list reference from the temporary document is invalid in this document
            self._first_format_cache[tag] = fmt
        return fmt

    def _render_live(self):
        """Update while streaming: only the live block changes, the scroll position is kept.

        Previously the whole document was rebuilt for every chunk of text (setHtml): it resets scrolling
        and relays out everything, hence the jitter and the "swallowed" mouse wheel.
        """
        live = self._live_block()
        if live is None or self._live_pos is None:
            self._render()
            return
        bar = self.history.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4  # the user is at the bottom edge: follow the text
        old = bar.value()
        self._set_live_html(self._block_html(live))
        bar.setValue(bar.maximum() if at_bottom else old)


class TimeMachineDialog(QDialog):
    """The time machine's window for one user message."""

    REWIND, FORK = "rewind", "fork"
    PREVIEW_CHARS = 300

    def __init__(self, parent, text: str, image_count: int = 0):
        super().__init__(parent)
        self.setWindowTitle("Time machine")
        self.choice = ""
        shown = text if len(text) <= self.PREVIEW_CHARS else text[:self.PREVIEW_CHARS].rstrip() + "…"
        if image_count:
            shown = (shown + "\n" if shown else "") + f"[images: {image_count}]"
        layout = QVBoxLayout(self)
        quote = QLabel(shown)
        quote.setWordWrap(True)
        quote.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.rewind_btn = QPushButton("Return to this point")
        self.rewind_btn.setToolTip("Delete this message and everything after it; the message goes back into the input field")
        self.fork_btn = QPushButton("Fork from here")
        self.fork_btn.setToolTip("A new chat with the messages before this one; this chat stays as it is")
        cancel = QPushButton("Cancel")
        note = QLabel("Return deletes this message and everything after it from the chat; it cannot be undone.")
        note.setWordWrap(True)
        note.setObjectName("status")
        layout.addWidget(quote)
        layout.addWidget(note)
        row = QHBoxLayout()
        row.addWidget(self.rewind_btn)
        row.addWidget(self.fork_btn)
        row.addStretch(1)
        row.addWidget(cancel)
        layout.addLayout(row)
        self.rewind_btn.clicked.connect(lambda: self._pick(self.REWIND))
        self.fork_btn.clicked.connect(lambda: self._pick(self.FORK))
        cancel.clicked.connect(self.reject)
        self.setMinimumWidth(440)

    def _pick(self, choice: str):
        self.choice = choice
        self.accept()

    def choose(self) -> str:
        """Shows the window; returns REWIND, FORK or "" (cancelled)."""
        self.exec()
        return self.choice
