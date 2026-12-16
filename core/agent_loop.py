"""The agent loop without Qt: request -> tool calls -> repeat, then a forced summary without tools.

ChatStreamer (worker.py) runs it for the chat and turns the callbacks into Qt signals; a subagent
(core/subagent.py) runs the same loop inside a delegate call with its own callbacks.
"""
import threading
from pathlib import Path

from core import diag, images, llm
from core.context_builder import estimate_request_tokens
from core.db import DEFAULT_MAX_STEPS
from core.tools import history_arguments, parse_text_tool_calls

CONTEXT_SAFETY = 1.15  # margin for token estimate error (on average it underestimates code by 15-20%)
KEEP_SCREENSHOTS = 2   # browser / desktop screenshots kept as pictures in the request; older ones become a short note
SCREENSHOT_INTRO = ("Screenshot from the last tool result above (attached for you to look at; this is not a "
                    "message from the user):")
SCREENSHOT_GONE = "[An earlier screenshot was here; removed to save context.]"
NO_VISION_NOTE = ("\n(This model cannot see images, so the screenshot is not shown to you: in the browser use "
                  "browser_read for the page text and the element numbers; the computer_* tools need a model that "
                  "sees images.)")

LIMIT_NUDGE = ("You have used up the tool call limit and cannot call tools any more. "
               "Reply to the user in plain text: what has been done and what is still left to do.")
# A model that announces an action ("Let me check the file:") and then stops without calling a tool or going on.
# The loop answers such a stop with an automatic "go on" (a hidden user message, not saved in the chat), at most
# COLON_NUDGES times per reply; the text before and after the nudge becomes one answer.
COLON_NUDGES = 3
COLON_NUDGE = ("Your last message ended with a colon, but nothing followed. Continue right now: do what you "
               "announced (call the tool or write the text you promised). Do not repeat what you already wrote.")
COLON_NOTICE = "The reply stopped after \":\", the model was nudged to continue"
STUCK_NUDGE = ("The tool {tool} returned the same error several times in a row, so tools are now disabled. "
               "Reply to the user in plain text: what worked, what did not, and why.")
REPEAT_NUDGE = ("You kept making the same {tool} call with the same arguments and kept getting the same result, "
                "so tools are now disabled. Reply to the user in plain text: what you found, what works, what does "
                "not, and what is still unclear.")
# A degenerate loop: the model streams the same short piece over and over ("ReadReadRead…") until max_tokens.
# The tail of the text is checked while it streams; a unit of up to LOOP_MAX_UNIT characters repeated at least
# LOOP_MIN_REPEATS times over at least LOOP_MIN_SPAN characters stops the request. The saved text keeps the
# start of the loop (LOOP_KEEP units) and "…".
LOOP_MIN_SPAN = 1200
LOOP_MIN_REPEATS = 12
LOOP_MAX_UNIT = 200
LOOP_CHECK_EVERY = 100  # characters between checks
LOOP_KEEP = 3
LOOP_NOTICE = "The model got stuck repeating the same text, the reply was stopped"
STEP_TEXT = 300    # characters of the model's text per step in the live step log (data/steps.log)
STEP_ARGS = 400    # characters of a call's arguments
STEP_RESULT = 300  # characters of a call's result


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _skip(*_args):
    pass


def stopped_at_colon(content: str, reasoning: str) -> bool:
    """The reply ends with a colon: the model announced something and stopped. With empty content the reasoning
    counts (Qwen 3.5 may stream its whole answer as reasoning)."""
    text = (content.strip() or reasoning.strip())
    if text.endswith("```"):  # a code block at the end is a finished answer, whatever its last line is
        return False
    text = text.rstrip("*_` \n")  # "**Plan:**" ends with a colon too
    return text.endswith((":", "："))


def repetition_tail(text: str) -> tuple[int, int]:
    """(unit length, length of the repeated tail) when the text ends in a degenerate loop, else (0, 0)."""
    n = len(text)
    if n < LOOP_MIN_SPAN:
        return 0, 0
    for unit in range(1, min(LOOP_MAX_UNIT, n // LOOP_MIN_REPEATS) + 1):
        span = max(LOOP_MIN_SPAN, LOOP_MIN_REPEATS * unit)
        if span > n:
            break
        tail = text[n - span:]
        if tail[unit:] == tail[:-unit]:  # equal to itself shifted by one unit: periodic
            start = n - span
            while start >= unit and text[start - unit:start] == text[start:start + unit]:
                start -= unit
            return unit, n - start
    return 0, 0


def trim_repetition(text: str) -> str:
    """The text with a degenerate repeated tail cut down to its first LOOP_KEEP units and "…"."""
    unit, span = repetition_tail(text)
    if not unit:
        return text
    return text[:len(text) - span + unit * LOOP_KEEP].rstrip() + " …"


class _LoopWatch:
    """Watches the streamed content and reasoning for a degenerate loop."""

    def __init__(self):
        self.checked = {"content": 0, "reasoning": 0}

    def looping(self, kind: str, text: str) -> bool:
        if len(text) - self.checked.get(kind, 0) < LOOP_CHECK_EVERY:
            return False
        self.checked[kind] = len(text)
        return repetition_tail(text)[0] > 0


def _join(head: str, tail: str) -> str:
    if not head:
        return tail
    if not tail:
        return head
    return head + "\n\n" + tail.lstrip("\n")


class AgentLoop:
    """One reply of a model with tools. run() returns True when the reply is complete, False when it was cancelled;
    model errors and context overflow raise llm.LLMError.

    Callbacks: on_delta(kind, text) with kind 'reasoning' | 'content' | 'notice'; on_tool_running(name, arguments);
    on_round(assistant, results) after every finished tool round; on_usage(prompt_tokens, completion_tokens, raw_estimate).
    After run(), content and reasoning hold the text of the last request (the final answer).
    """

    MAX_STEPS = DEFAULT_MAX_STEPS

    def __init__(self, base_url: str, api_key: str, model: str, temperature: float, max_tokens: int,
                 tools: list | None = None, router=None, max_steps: int | None = None,
                 context_limit: int | None = None, scale: float = 1.0, cancel: threading.Event | None = None,
                 on_delta=None, on_tool_running=None, on_round=None, on_usage=None, log_tag: str = ""):
        self.base_url, self.api_key, self.model = base_url, api_key, model
        self.temperature, self.max_tokens = temperature, max_tokens
        self.tools, self.router = tools, router
        self.max_steps = max_steps or self.MAX_STEPS  # how many "request, tool calls" rounds are allowed per reply
        # protection against overflowing the model's context: the limit is known only for a loaded model
        self.context_limit = context_limit
        self.reserve = min(max_tokens, context_limit // 4) if context_limit else 0  # room for the reply
        self.scale = scale  # correction of our estimate based on the server's measurements
        self.cancel = cancel or threading.Event()
        self.on_delta = on_delta or _skip
        self.on_tool_running = on_tool_running or _skip
        self.on_round = on_round or _skip
        self.on_usage = on_usage or _skip
        self.log_tag = log_tag
        self.content = self.reasoning = ""
        self.sees_images: bool | None = None  # found out on the first screenshot (llm.model_type)
        self._shot_messages: list[int] = []   # indexes of the screenshot messages added to the request

    # --- context check ---

    def estimate(self, messages: list, tools: list | None) -> tuple[int, int]:
        """(raw request estimate, estimate with the correction and the safety margin)."""
        raw = estimate_request_tokens(messages, tools)
        return raw, int(raw * self.scale * CONTEXT_SAFETY)

    def fits(self, messages: list, tools: list | None) -> bool:
        return not self.context_limit or self.estimate(messages, tools)[1] + self.reserve <= self.context_limit

    def overflow_error(self, messages: list, tools: list | None) -> llm.LLMError:
        estimated = self.estimate(messages, tools)[1]
        return llm.LLMError(
            f"The model's context is full: the request ≈{_fmt(estimated)} tok. and a reply of up to {_fmt(self.reserve)} do not fit "
            f"into {_fmt(self.context_limit)}. Start a new chat or remove files and tools."
        )

    # --- the loop ---

    def _request(self, messages: list, tools: list | None):
        """One request to the model: context check, a log entry, real token measurements from the server."""
        raw, estimated = self.estimate(messages, tools)
        diag.note(f"[req] {self.log_tag} request≈{estimated} tok. (raw estimate {raw}) limit={self.context_limit} "
                  f"{diag.memory_summary()}")
        if not self.fits(messages, tools):
            raise self.overflow_error(messages, tools)
        for kind, payload in llm.stream_chat(
            self.base_url, self.api_key, self.model, messages, self.temperature, self.max_tokens,
            cancel=self.cancel, tools=tools,
        ):
            if kind == "usage":
                self.on_usage(payload["prompt_tokens"], payload["completion_tokens"], raw)
                continue
            yield kind, payload

    # --- browser screenshots ---

    def _model_sees_images(self) -> bool:
        if self.sees_images is None:  # the same rule as for chat pictures: only a known text-only model is "llm"
            self.sees_images = llm.model_type(self.base_url, self.api_key, self.model) != "llm"
        return self.sees_images

    def _last_screenshot(self, results: list) -> str:
        """The newest screenshot announced in this round's results. For a model without vision the result gets a
        note instead (it is saved with the result, so the chat shows why the model did not look)."""
        found = ""
        for r in results:
            paths = images.tool_image_paths(r["content"])
            if not paths:
                continue
            if not self._model_sees_images():
                r["content"] = r["content"] + NO_VISION_NOTE
                continue
            found = paths[-1]
        return found

    def _add_screenshot(self, messages: list, path: str):
        """The picture goes into the request as a user message after the tool results (a tool message can hold
        only text); older screenshots of this reply are replaced by a note, so the context does not fill up."""
        from core.vision import VisionError, image_data_url
        try:
            url = image_data_url(Path(path))
        except VisionError as e:
            diag.note(f"[browser] screenshot not attached: {e}")
            return
        messages.append({"role": "user", "content": [{"type": "text", "text": SCREENSHOT_INTRO},
                                                     {"type": "image_url", "image_url": {"url": url}}]})
        self._shot_messages.append(len(messages) - 1)
        for index in self._shot_messages[:-KEEP_SCREENSHOTS]:
            messages[index] = {"role": "user", "content": SCREENSHOT_GONE}
        self._shot_messages = self._shot_messages[-KEEP_SCREENSHOTS:]

    def _stop_loop(self, step):
        """The streamed text went into a degenerate loop: cut it down, tell the window (it trims its copy by the
        same rule when the reply ends, ui.main_window._finish) and log it."""
        self.content, self.reasoning = trim_repetition(self.content), trim_repetition(self.reasoning)
        self.on_delta("notice", LOOP_NOTICE)
        diag.step(self.log_tag, f"STOPPED #{step}: the model was repeating the same text; the reply was cut")

    def run(self, messages: list) -> bool:
        messages = list(messages)
        use_tools = bool(self.tools and self.router)
        stuck = None
        nudges = 0
        carry_content = carry_reasoning = ""  # the text before a colon nudge: shown and saved with what follows
        for step_no in range(1, self.max_steps + 1):
            self.content = self.reasoning = ""
            calls = blocks = None
            cut = False
            watch = _LoopWatch()
            stream = self._request(messages, self.tools if use_tools else None)
            try:
                for kind, payload in stream:
                    if self.cancel.is_set():
                        return False
                    if kind == "tool_calls":
                        calls = payload
                        continue
                    if kind == llm.PROVIDER_BLOCKS:  # Anthropic: the turn with its thinking, sent back unchanged
                        blocks = payload
                        continue
                    if kind == "content":
                        self.content += payload
                    elif kind == "reasoning":
                        self.reasoning += payload
                    elif kind == "notice" and payload == llm.LENGTH_NOTICE:
                        cut = True
                    self.on_delta(kind, payload)
                    if kind in ("content", "reasoning") and watch.looping(kind, getattr(self, kind)):
                        self._stop_loop(step_no)
                        calls = blocks = None
                        cut = True  # no colon nudge: the reply is over
                        break
            finally:
                stream.close()  # a stopped stream closes the connection: the server stops generating
            if self.cancel.is_set():
                return False
            if not calls and not blocks and use_tools:  # the model wrote the call as text: LM Studio did not recognize it
                self.content, calls = parse_text_tool_calls(self.content)
                if not calls and not self.content.strip():
                    # Qwen 3.5 answering without thinking: no </think>, so LM Studio streams the whole answer,
                    # call included, as reasoning (and does not parse the call there); without this the reply stops
                    self.reasoning, calls = parse_text_tool_calls(self.reasoning)
            if not calls and not blocks and not cut and nudges < COLON_NUDGES \
                    and stopped_at_colon(self.content, self.reasoning):
                nudges += 1
                said = self.content.strip() or self.reasoning.strip()
                messages.append({"role": "assistant", "content": said})
                messages.append({"role": "user", "content": COLON_NUDGE})
                carry_content = _join(carry_content, self.content.strip())
                carry_reasoning = _join(carry_reasoning, self.reasoning.strip())
                self.on_delta("notice", COLON_NOTICE)
                if self.content.strip():  # the continuation goes on below on the screen
                    self.on_delta("content", "\n\n")
                elif self.reasoning.strip():
                    self.on_delta("reasoning", "\n\n")
                continue
            round_content = self.content  # this round's own text, for the request inside this reply
            self.content = _join(carry_content, self.content)
            self.reasoning = _join(carry_reasoning, self.reasoning)
            carry_content = carry_reasoning = ""
            if not calls or not use_tools:
                diag.step(self.log_tag, f"#{step_no} answer: {diag.one_line(self.content or self.reasoning, STEP_TEXT)}")
                return True
            api_calls = [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": history_arguments(c["arguments"])}}
                for c in calls
            ]
            results = []
            for c in calls:
                if self.cancel.is_set():
                    return False
                self.on_tool_running(c["name"], c["arguments"])
                results.append({
                    "tool_call_id": c["id"], "name": c["name"],
                    "content": self.router.handle(c["name"], c["arguments"]),
                })
            if self.cancel.is_set():
                return False  # the round is not finished: calls without results are not saved
            said = round_content.strip() or self.reasoning.strip()
            if said:
                diag.step(self.log_tag, f"#{step_no} says: {diag.one_line(said, STEP_TEXT)}")
            for c, r in zip(calls, results):
                diag.step(self.log_tag, f"#{step_no} {c['name']} {diag.one_line(c['arguments'], STEP_ARGS)}"
                                        f" -> {diag.one_line(r['content'], STEP_RESULT)}")
            shot = self._last_screenshot(results)
            assistant = {"role": "assistant", "content": round_content, "tool_calls": api_calls}
            if blocks:
                assistant[llm.PROVIDER_BLOCKS] = blocks
            messages.append(assistant)
            messages += [{"role": "tool", "tool_call_id": r["tool_call_id"], "content": r["content"]} for r in results]
            if shot:
                self._add_screenshot(messages, shot)
            self.on_round({"content": self.content, "reasoning": self.reasoning, "tool_calls": api_calls}, results)
            stuck = getattr(self.router, "stuck", None)  # a tool blocked because of a repeating error
            if stuck:
                break
        # The step limit (or a loop on a broken tool). Without a final word the user would be left
        # with nothing, so the model is asked to sum up without tools. This message does not go into the chat history.
        # (Context overflow is caught by _request: it stops the reply with a clear error before any request
        # that would not fit.)
        if stuck and getattr(self.router, "stuck_why", "") == "repeat":
            self.on_delta("notice", f"The model keeps repeating the same {stuck} call, continuing without tools")
            messages.append({"role": "user", "content": REPEAT_NUDGE.format(tool=stuck)})
            diag.step(self.log_tag, f"STOPPED: the same {stuck} call kept giving the same result; asking for a summary")
        elif stuck:
            self.on_delta("notice", f"Tool {stuck} keeps returning the same error, continuing without tools")
            messages.append({"role": "user", "content": STUCK_NUDGE.format(tool=stuck)})
            diag.step(self.log_tag, f"STOPPED: {stuck} kept returning the same error; asking for a summary")
        else:
            self.on_delta("notice", f"Reached the tool step limit ({self.max_steps})")
            messages.append({"role": "user", "content": LIMIT_NUDGE})
            diag.step(self.log_tag, f"STOPPED: the step limit ({self.max_steps}) is reached; asking for a summary")
        self.content = self.reasoning = ""
        watch = _LoopWatch()
        stream = self._request(messages, None)
        try:
            for kind, payload in stream:
                if self.cancel.is_set():
                    return False
                if kind == "content":
                    self.content += payload
                elif kind == "reasoning":
                    self.reasoning += payload
                if kind in ("content", "reasoning", "notice"):
                    self.on_delta(kind, payload)
                if kind in ("content", "reasoning") and watch.looping(kind, getattr(self, kind)):
                    self._stop_loop("summary")
                    break
        finally:
            stream.close()
        # a colon nudge on the last step: its text is still on the screen, so it stays in the answer too
        self.content = _join(carry_content, self.content)
        self.reasoning = _join(carry_reasoning, self.reasoning)
        return not self.cancel.is_set()
