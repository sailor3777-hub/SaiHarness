"""Writing text files (code, scripts, HTML, config) for the fs_write tool (pure Python, no Qt).

The model only sends the text; the encoding, line breaks and BOM are chosen here so that small models do not
have to get PowerShell quoting and -Encoding right:
- an existing file (overwrite / append) keeps its encoding (UTF-8, UTF-8 with BOM, cp1251) and line break style;
- a new file is UTF-8; PowerShell scripts get a BOM (Windows PowerShell 5.1 reads UTF-8 without a BOM as ANSI and
  breaks non-ASCII text), Windows scripts (.ps1, .bat, .cmd, .vbs) get CRLF, everything else LF;
- the encoding argument overrides the choice: utf-8, utf-8-bom, cp1251.
The text is written atomically (temporary file + replace); an overwritten file is kept as .bak first.
After writing, Python and JSON are checked for syntax: a problem is reported as a warning, the file stays written.
Returns (message, '') or (None, reason).
"""
import ast
import json
import os
import re
import shutil
from pathlib import Path

from core.files import IGNORE_DIRS, decode_for_edit, looks_binary_by_name

MAX_CHARS = 1_000_000
CRLF_EXT = {".ps1", ".psm1", ".psd1", ".bat", ".cmd", ".vbs"}
BOM_EXT = {".ps1", ".psm1", ".psd1"}
CMD_EXT = {".bat", ".cmd"}
ENCODINGS = {"utf-8": "utf-8", "utf8": "utf-8", "utf-8-bom": "utf-8-sig", "utf-8-sig": "utf-8-sig",
             "cp1251": "cp1251", "windows-1251": "cp1251"}
ENCODING_NAMES = {"utf-8": "UTF-8", "utf-8-sig": "UTF-8 with BOM", "cp1251": "cp1251"}
OFFICE_HINT = {".docx": "docx_write", ".xlsx": "xlsx_write"}
_FENCE = re.compile(r"\A[ \t]*```[^\n`]*\n(.*?)\n?[ \t]*```[ \t]*\Z", re.S)


def strip_fence(text: str) -> str:
    """Models often wrap the whole file in a Markdown code block: ```python ... ```. Only one block around everything."""
    m = _FENCE.match(text.strip("\r\n"))
    if m and "```" not in m.group(1):
        return m.group(1)
    return text


def _line_style(text: str) -> str:
    return "\r\n" if "\r\n" in text and "\n" not in text.replace("\r\n", "") else "\n"


def _check_syntax(path: Path, text: str) -> str:
    suffix = path.suffix.lower()
    if suffix in (".py", ".pyw"):
        try:
            ast.parse(text, filename=path.name)
        except SyntaxError as e:
            return f"Python syntax error at line {e.lineno}: {e.msg}"
    elif suffix == ".json":
        try:
            json.loads(text)
        except ValueError as e:
            return f"invalid JSON: {e}"
    return ""


def write_text(path: Path, content: str, overwrite: bool = False, append: bool = False,
               encoding: str = "") -> tuple[str | None, str]:
    suffix = path.suffix.lower()
    if overwrite and append:
        return None, "pass either overwrite=true or append=true, not both"
    if suffix in OFFICE_HINT:
        return None, f"this is not a text file; create {suffix} with {OFFICE_HINT[suffix]}"
    if looks_binary_by_name(path.name):
        return None, f"{suffix} is a binary format, fs_write writes only text files"
    if any(part in IGNORE_DIRS for part in path.parts):
        return None, "writing into service folders (.git, .venv, node_modules, ...) is not allowed"
    if path.is_dir():
        return None, "this path is a folder"
    if not isinstance(content, str):
        return None, "content must be a string with the file text"
    if len(content) > MAX_CHARS:
        return None, f"the text is too long (over {MAX_CHARS} characters); write it in parts with append=true"
    wanted = ""
    if encoding.strip():
        wanted = ENCODINGS.get(encoding.strip().lower(), "")
        if not wanted:
            return None, f"unknown encoding \"{encoding}\"; use utf-8, utf-8-bom or cp1251 (or leave it empty)"

    content = strip_fence(content) if suffix != ".md" else content
    exists = path.exists()
    if exists and not (overwrite or append):
        return None, ("the file already exists; to replace it pass overwrite=true (the old one will be kept as .bak), "
                      "to add to its end pass append=true; to change a part use fs_replace")
    if append and not content:
        return None, "content is empty, nothing to append"

    old_text, old_enc, newline = "", "", ("\r\n" if suffix in CRLF_EXT else "\n")
    if exists:
        try:
            raw = path.read_bytes()
        except OSError as e:
            return None, f"the file cannot be read ({e.__class__.__name__})"
        if raw:
            decoded, enc = decode_for_edit(raw)
            if decoded is None:
                if append or not wanted:
                    return None, f"the existing file cannot be kept as is: {enc}; pass encoding to replace it"
            else:
                old_text, old_enc, newline = decoded, enc, _line_style(decoded)
    target_enc = wanted or old_enc or ("utf-8-sig" if suffix in BOM_EXT else "utf-8")
    if append and old_enc and wanted and wanted != old_enc:
        return None, f"the file is in {ENCODING_NAMES[old_enc]}; appending in another encoding would break it"

    body = content.replace("\r\n", "\n").replace("\r", "\n")
    if body and not body.endswith("\n"):
        body += "\n"
    if append and old_text and not old_text.endswith(("\n", "\r")):
        body = "\n" + body
    body = body.replace("\n", newline)
    try:
        data = body.encode(target_enc)
    except UnicodeEncodeError as e:
        return None, (f"the text has characters that {ENCODING_NAMES[target_enc]} cannot store "
                      f"(\"{e.object[e.start:e.end]}\"); use encoding utf-8 or remove them")
    if append and old_enc == "utf-8-sig" and data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]  # one BOM at the start of the file is enough

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".sai-tmp")
    backup = ""
    try:
        if append and exists:
            tmp.write_bytes(raw + data)
        else:
            tmp.write_bytes(data)
            if exists and overwrite:
                bak, n = path.with_name(path.name + ".bak"), 0
                while bak.exists():
                    n += 1
                    bak = path.with_name(f"{path.name}.bak.{n}")
                shutil.copy2(path, bak)
                backup = str(bak)
        os.replace(tmp, path)
    except OSError as e:
        return None, f"writing failed ({e.__class__.__name__}: {e.strerror or e}); the file was not changed"
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass

    full = (old_text.replace("\r\n", "\n") if append else "") + body.replace("\r\n", "\n")
    lines = full.count("\n")
    action = "appended to" if append and exists else ("replaced" if exists else "created")
    style = "CRLF" if newline == "\r\n" else "LF"
    msg = f"Done: {action} {path} ({lines} lines, {ENCODING_NAMES[target_enc]}, {style})."
    if backup:
        msg += f" Copy of the previous file: {backup}."
    problem = _check_syntax(path, full)
    if problem:
        msg += f" Warning: {problem}. The file is written; fix it with fs_replace."
    if suffix in CMD_EXT and any(ord(ch) > 127 for ch in body):
        msg += (" Warning: cmd.exe reads .bat/.cmd in the console code page, non-ASCII text will be garbled; "
                "keep the script ASCII or put chcp 65001 at its start.")
    return msg, ""
