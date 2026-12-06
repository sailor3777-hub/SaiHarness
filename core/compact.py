"""Chat compaction (no Qt): the chat's own model summarizes the older part of the chat, and from then on the model
gets that summary instead of those messages.

The summary is saved as a messages row with role 'compact' at the end of the chat; its compact_keep says how many rows
right before it are still sent as they are (the last KEEP_TURNS turns). Nothing is deleted: the chat window keeps
showing every message, only the request changes (core.context_builder.split_history / build_messages). A second
compaction summarizes the previous summary together with the rows after it. Rewind and fork need nothing special:
a compaction row after the rewind point is deleted with the rest, a fork copies it with the rows before it.

A chat that no longer fits into the model's context is summarized in parts: each request carries the summary so far
plus as much of the transcript as fits, and the model returns the updated summary.
"""
import json
import re
import threading
from dataclasses import dataclass

from core import images, llm
from core.context_builder import COMPACT_ROLE, split_history
from core.files import estimate_tokens
from core.tools import describe_call

KEEP_TURNS = 2                # the last user turns (with their replies and tool calls) stay as they are
TOOL_RESULT_CHARS = 1500      # a tool result goes into the transcript cut to this length
MIN_SUMMARY_TOKENS = 2048     # the reply limit of a summary request, if the profile's max_tokens is smaller
SUMMARY_WORDS = 1000          # the length asked for
CONTEXT_SAFETY = 1.15         # the same margin as the reply guard (core.agent_loop)
MIN_CHUNK_TOKENS = 400        # less room than this for the transcript: the context is too small to summarize in parts

COMPACT_PROMPT = f"""You compress a conversation between a user and an AI assistant (which may call tools) into a \
summary that will replace it in the assistant's context. The assistant will continue the conversation knowing only \
this summary and the most recent messages, so keep everything needed to go on:
- the user's goals, requests and preferences, and what is still open;
- decisions made and their reasons;
- facts and results: file paths, names, numbers, commands, code identifiers, URLs, errors and how they were solved;
- what has been done (including tool calls that changed something) and what is left to do.
Leave out greetings, repetition and the bulk of tool output (keep only what matters from it).
Write in the language the conversation is mostly in. Use short Markdown sections and bullet points, as short as \
completeness allows, at most about {SUMMARY_WORDS} words. Do not add anything that was not in the conversation, do not \
answer the user or continue the task: output only the summary."""

_THINK = re.compile(r"^\s*<think>.*?</think>\s*", re.S)


class CompactError(llm.LLMError):
    """Compaction cannot be done; the text can be shown to the user."""


@dataclass
class Plan:
    previous: str     # the summary of an earlier compaction ("" if none)
    rows: list        # the rows to summarize (after the earlier summary, before the kept tail)
    keep: int         # how many rows at the end of the chat stay as they are
    last_id: int | None  # the chat's last message when the plan was made (the result is saved only if it is unchanged)


def _field(row, key: str):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def plan(history, keep_turns: int = KEEP_TURNS) -> Plan | None:
    """What a compaction of this history would summarize; None if there is nothing new to summarize.

    The kept tail starts at a user message, so a tool call is never cut from its results. With fewer turns than
    keep_turns + 1, fewer are kept (with one turn everything is summarized)."""
    history = list(history)
    previous, rows = split_history(history)
    users = [i for i, r in enumerate(rows) if r["role"] == "user"]
    if not users:
        return None
    keep_turns = max(0, min(keep_turns, len(users) - 1))
    cut = users[len(users) - keep_turns] if keep_turns else len(rows)
    old = rows[:cut]
    if not any(r["role"] in ("user", "assistant", "tool") and (r["content"] or _field(r, "tool_calls")) for r in old):
        return None
    ids = [_field(r, "id") for r in history]
    return Plan(previous, old, len(rows) - cut, ids[-1] if ids else None)


def transcript_entries(rows) -> list[str]:
    """The rows as plain text for the summarizing model (tool calls described, tool results cut, reasoning and the
    harness's own "System" notes left out)."""
    out = []
    for r in rows:
        role, content = r["role"], (r["content"] or "").strip()
        if role == "user":
            pictures = images.decode_paths(_field(r, "images") or "")
            note = f"\n[{len(pictures)} image(s) attached]" if pictures else ""
            if content or note:
                out.append(f"User: {content}{note}")
        elif role == "assistant":
            calls = _field(r, "tool_calls") or ""
            described = []
            if calls:
                try:
                    for c in json.loads(calls):
                        fn = c.get("function", {})
                        described.append(describe_call(fn.get("name", "?"), fn.get("arguments", "")))
                except (ValueError, AttributeError, TypeError):
                    described.append("(tool calls)")
            text = content + ("\n" if content and described else "") + "\n".join(f"[calls tool: {d}]" for d in described)
            if text:
                out.append(f"Assistant: {text}")
        elif role == "tool":
            name = _field(r, "tool_name") or "tool"
            shown = content if len(content) <= TOOL_RESULT_CHARS else \
                content[:TOOL_RESULT_CHARS].rstrip() + f" … [{len(content) - TOOL_RESULT_CHARS} more chars cut]"
            out.append(f"Tool result ({name}): {shown}")
    return out


def _request_text(previous: str, chunk: str, part: int, parts: int) -> str:
    head = f"Summary so far:\n\n{previous.strip()}\n\n" if previous.strip() else ""
    which = "The conversation" if parts == 1 else f"The conversation, part {part} of {parts}"
    task = ("Write the summary." if not head else
            "Write the updated summary: everything important from the summary so far plus this part.")
    return f"{head}{which}:\n\n<conversation>\n{chunk}\n</conversation>\n\n{task}"


def _chunks(entries: list[str], budget: int | None) -> list[str]:
    """The transcript in parts of at most budget tokens (None: one part); an entry longer than a part is cut."""
    if budget is None:
        return ["\n\n".join(entries)]
    parts, current, used = [], [], 0
    for e in entries:
        tokens = estimate_tokens(e) + 2
        if tokens > budget:
            keep = max(200, int(len(e) * budget / tokens) - 100)
            e = e[:keep].rstrip() + " … [cut to fit the context]"
            tokens = estimate_tokens(e) + 2
        if current and used + tokens > budget:
            parts.append("\n\n".join(current))
            current, used = [], 0
        current.append(e)
        used += tokens
    if current:
        parts.append("\n\n".join(current))
    return parts


def summarize(p: Plan, base_url: str, api_key: str, model: str, temperature: float, max_tokens: int,
              context_limit: int | None = None, scale: float = 1.0, cancel: threading.Event | None = None,
              progress=None, stream=None) -> str | None:
    """The new summary for the plan; None if cancelled. Errors raise llm.LLMError (CompactError for our own)."""
    stream = stream or llm.stream_chat
    cancel = cancel or threading.Event()
    progress = progress or (lambda _text: None)
    max_tokens = max(int(max_tokens or 0), MIN_SUMMARY_TOKENS)
    entries = transcript_entries(p.rows)
    if not entries:
        raise CompactError("Nothing to compact")
    budget = None
    if context_limit:
        reserve = min(max_tokens, context_limit // 4)
        max_tokens = reserve
        room = int(context_limit / (max(1.0, scale) * CONTEXT_SAFETY)) - reserve
        # the summary so far grows up to about the reply limit; the prompt and the request text come on top
        budget = room - estimate_tokens(COMPACT_PROMPT) - max(estimate_tokens(p.previous), reserve) - 200
        if budget < MIN_CHUNK_TOKENS:
            raise CompactError(f"The model's context ({context_limit} tok.) is too small to write a summary. "
                               "Load the model with a larger context or lower Max tokens of the profile.")
    chunks = _chunks(entries, budget)
    summary = p.previous
    for n, chunk in enumerate(chunks, 1):
        label = "Compacting the chat" + (f": part {n} of {len(chunks)}" if len(chunks) > 1 else "")
        progress(label + "…")
        messages = [{"role": "system", "content": COMPACT_PROMPT},
                    {"role": "user", "content": _request_text(summary, chunk, n, len(chunks))}]
        content = reasoning = notice = ""
        for kind, payload in stream(base_url, api_key, model, messages, min(temperature, 0.3), max_tokens,
                                    cancel=cancel):
            if cancel.is_set():
                return None
            if kind == "content":
                content += payload
                progress(f"{label}… {len(content)} chars")
            elif kind == "reasoning":
                reasoning += payload
                if not content:
                    progress(f"{label}… (reasoning)")
            elif kind == "notice":
                notice = f"{notice} · {payload}" if notice else payload
        if cancel.is_set():
            return None
        content = _THINK.sub("", content).strip()
        if not content and llm.answer_in_reasoning(content, reasoning, notice):
            content = reasoning.strip()
        if not content:
            if llm.LENGTH_NOTICE in notice:
                raise CompactError("The model used up Max tokens before writing the summary "
                                   "(reasoning takes tokens too). Raise Max tokens of the profile.")
            raise CompactError("The model returned an empty summary" + (f" ({notice})" if notice else ""))
        summary = content
    return summary
