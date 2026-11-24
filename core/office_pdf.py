"""Creating PDF files for the pdf_write tool (no Qt here: printing runs in pdf_render.py, a separate process).

Markdown → HTML (markdown-it-py, raw HTML escaped) with a print stylesheet → Qt WebEngine printToPdf (A4).
Pictures ![](path) are looked up by the caller's resolver and embedded as data URLs; the renderer loads nothing else.
"""
import base64
import html as _html
import json
import mimetypes
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from core.office import MAX_MARKDOWN_CHARS, _atomic_save, _prepare_target

SCRIPT = Path(__file__).resolve().parent.parent / "pdf_render.py"
RENDER_TIMEOUT = 60.0       # page load + printing inside the renderer
PROCESS_GRACE = 20.0        # margin for Chromium to start and shut down
MAX_IMAGE_BYTES = 15_000_000
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".bmp": "image/bmp", ".svg": "image/svg+xml"}

# (path or None, reason): the caller decides which folders pictures may come from
ImageResolver = Callable[[str], tuple[Path | None, str]]

CSS = """
@page { size: A4; }
body { font-family: "Segoe UI", Arial, sans-serif; font-size: 11pt; line-height: 1.45; color: #1a1a1a; }
h1, h2, h3, h4 { color: #1f3a5f; line-height: 1.2; margin: 1.1em 0 0.45em; page-break-after: avoid; }
h1 { font-size: 22pt; border-bottom: 2px solid #1f3a5f; padding-bottom: 4px; }
h2 { font-size: 16pt; }
h3 { font-size: 13pt; }
h4, h5, h6 { font-size: 11.5pt; }
p { margin: 0.4em 0 0.6em; }
a { color: #1d5fa8; text-decoration: none; }
code { font-family: Consolas, "Courier New", monospace; font-size: 9.5pt; background: #f1f3f5; padding: 0 3px; border-radius: 3px; }
pre { background: #f6f8fa; border: 1px solid #dde1e5; border-radius: 4px; padding: 8px 10px; white-space: pre-wrap;
      word-wrap: break-word; page-break-inside: avoid; }
pre code { background: none; padding: 0; font-size: 9pt; }
blockquote { margin: 0.6em 0; padding: 2px 12px; border-left: 4px solid #c5cdd6; color: #4a5563; }
table { border-collapse: collapse; margin: 0.6em 0 0.9em; width: auto; max-width: 100%; }
th, td { border: 1px solid #b8c0c8; padding: 4px 8px; text-align: left; vertical-align: top; }
th { background: #e8edf2; }
tr { page-break-inside: avoid; }
img { max-width: 100%; max-height: 240mm; display: block; margin: 0.5em 0; page-break-inside: avoid; }
body > :first-child { margin-top: 0; }
hr { border: none; border-top: 1px solid #c5cdd6; margin: 1.2em 0; }
.missing { color: #a33; font-style: italic; }
"""


def _image_src(src: str, resolve: ImageResolver | None) -> tuple[str | None, str]:
    """A data URL for a picture, or (None, reason)."""
    if resolve is None:
        return None, "pictures are not available here"
    path, reason = resolve(src)
    if path is None:
        return None, reason
    mime = IMAGE_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0]
    if not mime or not mime.startswith("image/"):
        return None, f"not a picture: {path.name}"
    if path.stat().st_size > MAX_IMAGE_BYTES:
        return None, f"the picture is too large: {path.name}"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}", ""


def markdown_to_html(markdown: str, resolve: ImageResolver | None = None) -> tuple[str, list[str], str]:
    """A whole HTML page, warnings (pictures that were left out) and the title (the first heading)."""
    from markdown_it import MarkdownIt
    md = MarkdownIt("commonmark", {"html": False, "typographer": False}).enable(["table", "strikethrough"])
    tokens = md.parse(markdown)
    warnings: list[str] = []
    title = ""
    for i, tok in enumerate(tokens):
        if not title and tok.type == "heading_open" and i + 1 < len(tokens):
            title = tokens[i + 1].content
        for child in tok.children or []:
            if child.type != "image":
                continue
            src = child.attrGet("src") or ""
            data, reason = _image_src(src, resolve)
            if data:
                child.attrSet("src", data)
            else:
                warnings.append(f"picture {src!r} left out: {reason}")
                child.type, child.tag, child.attrs, child.children = "text", "", {}, None
                child.content = f"[picture: {child.content or src}]"
    body = md.renderer.render(tokens, md.options, {})
    page = (f"<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"><title>{_html.escape(title)}</title>"
            f"<style>{CSS}</style></head><body>\n{body}</body></html>\n")
    return page, warnings, title


def _set_title(pdf_path: Path, title: str):
    """Chromium does not put the HTML title into the PDF; pypdf adds it (a failure leaves the file as it is)."""
    if not title:
        return
    try:
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter(clone_from=PdfReader(str(pdf_path)))
        writer.add_metadata({"/Title": title, "/Creator": "SaiHarness"})
        with open(pdf_path, "wb") as f:
            writer.write(f)
    except Exception:
        pass


def render_pdf(html_text: str, pdf_path: Path, timeout: float = RENDER_TIMEOUT):
    """Prints the HTML to pdf_path through pdf_render.py; RuntimeError with a reason on failure."""
    with tempfile.TemporaryDirectory(prefix="sai-pdf-") as work:
        page = Path(work) / "page.html"
        page.write_text(html_text, encoding="utf-8")
        cmd = [sys.executable, str(SCRIPT), str(page), str(pdf_path), str(timeout)]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout + PROCESS_GRACE,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise RuntimeError("the PDF renderer did not answer in time") from None
    out = proc.stdout.decode("utf-8", "replace")
    for line in reversed(out.splitlines()):
        if line.startswith("SAIJSON:"):
            data = json.loads(line[len("SAIJSON:"):])
            if data.get("ok") and pdf_path.exists() and pdf_path.stat().st_size > 0:
                return
            raise RuntimeError(data.get("error", "the PDF was not created"))
    raise RuntimeError(f"the PDF renderer exited without a result (code {proc.returncode})")


def write_pdf(markdown: str, path: Path, overwrite: bool = False,
              resolve: ImageResolver | None = None) -> tuple[str | None, str]:
    if not markdown.strip():
        return None, "markdown is empty"
    if len(markdown) > MAX_MARKDOWN_CHARS:
        return None, f"the text is too long (over {MAX_MARKDOWN_CHARS} characters)"
    reason = _prepare_target(path, overwrite, (".pdf",))
    if reason:
        return None, reason
    page, warnings, title = markdown_to_html(markdown, resolve)

    def save(tmp: Path):
        render_pdf(page, tmp)
        _set_title(tmp, title)

    try:
        backup = _atomic_save(path, save, overwrite)
    except RuntimeError as e:
        return None, f"the PDF was not created: {e}"
    except OSError as e:
        return None, f"writing failed ({e.__class__.__name__}: {e.strerror or e})"
    extra = f" Copy of the previous file: {backup}." if backup else ""
    notes = (" Warnings: " + "; ".join(warnings) + ".") if warnings else ""
    return f"Done: created the PDF {path}.{extra}{notes}", ""
