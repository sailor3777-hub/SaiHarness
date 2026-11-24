"""Creating PowerPoint files for the pptx_write tool (pure Python, no Qt; python-pptx + markdown-it-py).

The presentation is written as Markdown: every # or ## heading starts a slide (its title), --- starts a slide
without a title; lists become bullets (nested, 1. numbered), ### headings bold lines, code blocks monospace,
tables real PowerPoint tables, ![](path) pictures; a paragraph starting with "Notes:" and everything after it
up to the next slide go to the speaker notes. A first # slide with only a line or two of text is the title slide.
Slides are 16:9; text, tables and pictures are placed by the code (the template's body placeholders are not used),
and the font size is picked so the text fits.
"""
import io
import math
import re
from pathlib import Path

from core.office import CODE_FONT, MAX_MARKDOWN_CHARS, _atomic_save, _prepare_target
from core.office_pdf import ImageResolver

MAX_SLIDES = 200
MAX_TABLE_CELLS = 400
NATIVE_IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}
NOTES_RE = re.compile(r"^\s*(speaker\s+)?notes?\s*:\s*", re.IGNORECASE)

SLIDE_W, SLIDE_H = 13.333, 7.5          # inches, 16:9
MARGIN = 0.6
TITLE_TOP, TITLE_H = 0.35, 1.0
BODY_TOP, BODY_BOTTOM = 1.65, 7.05
GAP = 0.4
BODY_SIZES = (26, 24, 22, 20, 18, 16, 14, 12)
TITLE_COLOR, ACCENT, TEXT_COLOR, MUTED = "1F3A5F", "2E75B6", "1A1A1A", "5A6570"


class _Slide:
    def __init__(self, title: str = "", level: int = 0):
        self.title, self.level = title, level
        self.paras: list[dict] = []      # {"kind": bullet|number|text|code|quote|heading, "depth", "runs", "num"}
        self.visuals: list[tuple] = []   # ("table", rows, head_rows) | ("image", path)
        self.notes: list[str] = []

    def empty(self) -> bool:
        return not (self.title or self.paras or self.visuals or self.notes)


def _runs(children) -> list[tuple]:
    """Inline tokens → [(text, bold, italic, code, link)]."""
    out, bold, italic, link = [], False, False, None
    for tok in children or []:
        t = tok.type
        if t == "strong_open": bold = True
        elif t == "strong_close": bold = False
        elif t == "em_open": italic = True
        elif t == "em_close": italic = False
        elif t == "link_open": link = tok.attrGet("href")
        elif t == "link_close": link = None
        elif t in ("softbreak", "hardbreak"): out.append((" ", bold, italic, False, None))
        elif t in ("text", "code_inline", "html_inline", "s_open", "s_close"):
            if tok.content:
                out.append((tok.content, bold, italic, t == "code_inline", link))
        elif t == "image":
            out.append((tok.content or "", bold, italic, False, None))
    return out


def _plain(runs) -> str:
    return "".join(r[0] for r in runs)


def parse_slides(markdown: str) -> list[_Slide]:
    from markdown_it import MarkdownIt
    tokens = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"]).parse(markdown)
    slides: list[_Slide] = []
    cur = _Slide()
    lists: list[list] = []           # [kind, counter] per open list
    quote, notes_mode = 0, False
    table = None

    def new_slide(title="", level=0):
        nonlocal cur, notes_mode
        if not cur.empty():
            slides.append(cur)
        cur, notes_mode = _Slide(title, level), False

    def add_para(kind, runs, depth=0, num=0):
        if notes_mode:
            text = _plain(runs).strip()
            if text:
                cur.notes.append(("  " * depth + ("- " if kind == "bullet" else f"{num}. " if kind == "number" else "")) + text)
        else:
            cur.paras.append({"kind": kind, "depth": depth, "runs": runs, "num": num})

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        t = tok.type
        if t == "heading_open":
            inline = tokens[i + 1]
            level = int(tok.tag[1:])
            if level <= 2:
                new_slide(inline.content.strip(), level)
            else:
                add_para("heading", _runs(inline.children))
            i += 3
            continue
        if t == "paragraph_open":
            inline = tokens[i + 1]
            if table is not None:
                table["cell"].append(inline.content)
                i += 3
                continue
            runs = _runs(inline.children)
            images = [c for c in inline.children or [] if c.type == "image"]
            if images and not notes_mode:
                for c in images:
                    cur.visuals.append(("image", c.attrGet("src") or "", c.content))
                runs = [r for r in _runs([c for c in inline.children if c.type != "image"]) if r[0].strip()]
                if not runs:
                    i += 3
                    continue
            if not notes_mode and runs and NOTES_RE.match(runs[0][0]):
                notes_mode = True
                first = NOTES_RE.sub("", runs[0][0], count=1)
                runs = ([(first,) + runs[0][1:]] if first else []) + runs[1:]
            if lists:
                kind, depth = lists[-1][0], len(lists) - 1
                if tokens[i - 1].type == "list_item_open":
                    lists[-1][1] += 1
                    add_para(kind, runs, depth, lists[-1][1])
                else:                       # a second paragraph inside one list item
                    add_para("text", runs, depth + 1)
            else:
                add_para("quote" if quote else "text", runs)
            i += 3
            continue
        if t in ("bullet_list_open", "ordered_list_open"):
            start = int(tok.attrGet("start") or 1) if t == "ordered_list_open" else 1
            lists.append(["bullet" if t == "bullet_list_open" else "number", start - 1])
        elif t in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
        elif t == "blockquote_open":
            quote += 1
        elif t == "blockquote_close":
            quote -= 1
        elif t in ("fence", "code_block"):
            if notes_mode:
                cur.notes.append(tok.content.rstrip("\n"))
            else:
                for line in tok.content.rstrip("\n").split("\n"):
                    cur.paras.append({"kind": "code", "depth": 0, "runs": [(line or " ", False, False, True, None)], "num": 0})
        elif t == "hr":
            new_slide()
        elif t == "table_open":
            table = {"rows": [], "row": None, "cell": None, "head": 0}
        elif t == "tr_open":
            table["row"] = []
        elif t in ("th_open", "td_open"):
            table["cell"] = []
            if t == "th_open":
                table["head"] = len(table["rows"]) + 1
        elif t in ("th_close", "td_close"):
            table["row"].append(" ".join(table["cell"]))
            table["cell"] = None
        elif t == "inline" and table is not None and table["cell"] is not None:
            table["cell"].append(tok.content)
        elif t == "tr_close":
            table["rows"].append(table["row"])
        elif t == "table_close":
            if table["rows"]:
                if notes_mode:
                    cur.notes.extend(" | ".join(r) for r in table["rows"])
                else:
                    cur.visuals.append(("table", table["rows"], table["head"]))
            table = None
        i += 1
    if not cur.empty():
        slides.append(cur)
    return slides


# ---------------------------------------------------------------- drawing

def _rgb(hex_color: str):
    from pptx.dml.color import RGBColor
    return RGBColor.from_string(hex_color)


def _set_bullet(paragraph, kind: str, depth: int, num: int, size: int):
    """Bullets on a text box paragraph (a text box has none by default): a:buChar / a:buAutoNum / a:buNone."""
    from pptx.oxml.ns import qn
    from lxml import etree
    pPr = paragraph._p.get_or_add_pPr()
    for tag in ("a:buFont", "a:buChar", "a:buAutoNum", "a:buNone"):
        for el in pPr.findall(qn(tag)):
            pPr.remove(el)
    if kind in ("bullet", "number"):
        step = int(size * 1.3 * 12700)            # hanging indent in EMU, a bit more than the bullet's width
        pPr.set("marL", str(step * (depth + 1)))
        pPr.set("indent", str(-step))
        if kind == "bullet":
            font = etree.SubElement(pPr, qn("a:buFont"))
            font.set("typeface", "Arial")
            etree.SubElement(pPr, qn("a:buChar")).set("char", "•" if depth % 2 == 0 else "–")
        else:
            auto = etree.SubElement(pPr, qn("a:buAutoNum"))
            auto.set("type", "arabicPeriod")
            auto.set("startAt", str(max(num, 1)))
    else:
        indent = int(size * 1.3 * 12700) * depth
        if indent:
            pPr.set("marL", str(indent))
        etree.SubElement(pPr, qn("a:buNone"))


def _fill_runs(paragraph, runs, size: int, color: str, base_bold=False, base_italic=False, mono=False):
    from pptx.util import Pt
    for text, bold, italic, code, link in runs or [(" ", False, False, False, None)]:
        run = paragraph.add_run()
        run.text = text
        f = run.font
        f.size = Pt(size)
        f.bold = (bold or base_bold) or None
        f.italic = (italic or base_italic) or None
        f.color.rgb = _rgb(color)
        if code or mono:
            f.name = CODE_FONT
        if link and re.match(r"^(https?|mailto):", link, re.IGNORECASE):
            run.hyperlink.address = link


def _text_lines(paras, size: int, width_in: float) -> float:
    """Estimated height of the text in lines of the body size (code is smaller, headings take a bit more)."""
    total = 0.0
    for p in paras:
        psize = size - 4 if p["kind"] == "code" else size
        indent = (p["depth"] + (1 if p["kind"] in ("bullet", "number") else 0)) * psize * 1.3 / 72
        per_line = max(8, int((width_in - indent) * 72 / (psize * 0.52)))
        n = max(1, math.ceil(len(_plain(p["runs"])) / per_line))
        total += n * psize / size + (0.0 if p["kind"] == "code" else 0.35)
    return total


def _pick_size(paras, width_in: float, height_in: float) -> tuple[int, bool]:
    for size in BODY_SIZES:
        if _text_lines(paras, size, width_in) * size * 1.2 / 72 <= height_in:
            return size, True
    return BODY_SIZES[-1], False


def _draw_text(slide, paras, left, top, width, height) -> bool:
    from pptx.enum.text import MSO_AUTO_SIZE
    from pptx.util import Inches, Pt
    size, fits = _pick_size(paras, width, height)
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = box.text_frame
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.NONE
    tf.margin_left = tf.margin_right = Inches(0.05)
    for k, p in enumerate(paras):
        para = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
        kind = p["kind"]
        if kind == "code":
            if k and paras[k - 1]["kind"] != "code":
                para.space_before = Pt(size * 0.5)
            _set_bullet(para, "text", 0, 0, size)
            _fill_runs(para, p["runs"], size - 4, TEXT_COLOR, mono=True)
            continue
        para.space_before = Pt(size * 0.35)
        _set_bullet(para, kind if kind in ("bullet", "number") else "text", p["depth"], p["num"], size)
        if kind == "heading":
            _fill_runs(para, p["runs"], size + 2, TITLE_COLOR, base_bold=True)
        elif kind == "quote":
            _fill_runs(para, p["runs"], size, MUTED, base_italic=True)
        else:
            _fill_runs(para, p["runs"], size, TEXT_COLOR)
    return fits


def _draw_table(slide, rows, head, left, top, width, height):
    from pptx.util import Inches, Pt
    cols = max(len(r) for r in rows)
    size = 18 if len(rows) <= 6 else 14 if len(rows) <= 10 else 11 if len(rows) <= 16 else 9
    row_h = min(height / len(rows), size * 2.2 / 72)
    shape = slide.shapes.add_table(len(rows), cols, Inches(left), Inches(top), Inches(width), Inches(row_h * len(rows)))
    table = shape.table
    table.first_row = head > 0
    for r, row in enumerate(rows):
        table.rows[r].height = Inches(row_h)
        for c in range(cols):
            cell = table.cell(r, c)
            cell.margin_top = cell.margin_bottom = Inches(0.03)
            cell.text = row[c] if c < len(row) else ""
            for para in cell.text_frame.paragraphs:
                for run in para.runs:
                    run.font.size = Pt(size)
                    run.font.bold = True if r < head else None


def _image_stream(path: Path):
    """A file PowerPoint can show, or a PNG converted by Pillow (webp and the like); also the pixel size."""
    from PIL import Image
    with Image.open(path) as im:
        size = im.size
        if path.suffix.lower() in NATIVE_IMAGE_TYPES:
            return str(path), size
        buf = io.BytesIO()
        im.convert("RGBA" if "A" in im.getbands() else "RGB").save(buf, "PNG")
        buf.seek(0)
        return buf, size


def _draw_image(slide, source, px, left, top, width, height):
    from pptx.util import Inches
    w, h = px
    scale = min(width / w, height / h)
    dw, dh = w * scale, h * scale
    slide.shapes.add_picture(source, Inches(left + (width - dw) / 2), Inches(top + (height - dh) / 2),
                             Inches(dw), Inches(dh))


def _title(slide, text, size=32):
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Inches, Pt
    ph = slide.shapes.title
    ph.left, ph.top, ph.width, ph.height = Inches(MARGIN), Inches(TITLE_TOP), Inches(SLIDE_W - 2 * MARGIN), Inches(TITLE_H)
    tf = ph.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.BOTTOM
    tf.text = text
    for para in tf.paragraphs:
        para.alignment = PP_ALIGN.LEFT
        for run in para.runs:
            run.font.size, run.font.bold, run.font.color.rgb = Pt(size if len(text) <= 60 else size - 6), True, _rgb(TITLE_COLOR)
    bar = slide.shapes.add_shape(1, Inches(MARGIN), Inches(TITLE_TOP + TITLE_H + 0.06), Inches(1.6), Inches(0.06))
    bar.fill.solid()
    bar.fill.fore_color.rgb = _rgb(ACCENT)
    bar.line.fill.background()


def _is_title_slide(s: _Slide, index: int) -> bool:
    return (index == 0 and s.level == 1 and s.title and not s.visuals
            and len(s.paras) <= 3 and all(p["kind"] == "text" for p in s.paras))


def build(slides: list[_Slide], resolve: ImageResolver | None) -> tuple[object, list[str]]:
    from pptx import Presentation
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches, Pt
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(SLIDE_W), Inches(SLIDE_H)
    title_layout, title_only, blank = prs.slide_layouts[0], prs.slide_layouts[5], prs.slide_layouts[6]
    warnings: list[str] = []
    for n, s in enumerate(slides, 1):
        if _is_title_slide(s, n - 1):
            slide = prs.slides.add_slide(title_layout)
            title, sub = slide.shapes.title, slide.placeholders[1]
            title.left, title.top, title.width, title.height = Inches(1), Inches(2.0), Inches(SLIDE_W - 2), Inches(1.8)
            sub.left, sub.top, sub.width, sub.height = Inches(1), Inches(4.0), Inches(SLIDE_W - 2), Inches(1.5)
            title.text_frame.text = s.title
            for run in title.text_frame.paragraphs[0].runs:
                run.font.size, run.font.bold, run.font.color.rgb = Pt(44 if len(s.title) <= 50 else 36), True, _rgb(TITLE_COLOR)
            if s.paras:
                tf = sub.text_frame
                for k, p in enumerate(s.paras):
                    para = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
                    para.alignment = PP_ALIGN.CENTER
                    _fill_runs(para, p["runs"], 22, MUTED)
            else:
                sub._element.getparent().remove(sub._element)
        else:
            slide = prs.slides.add_slide(title_only if s.title else blank)
            if s.title:
                _title(slide, s.title)
            top = BODY_TOP if s.title else 0.6
            height = BODY_BOTTOM - top
            width = SLIDE_W - 2 * MARGIN
            visuals = []
            for v in s.visuals:
                if v[0] == "table":
                    cells = sum(len(r) for r in v[1])
                    if cells > MAX_TABLE_CELLS:
                        warnings.append(f"slide {n}: the table has more than {MAX_TABLE_CELLS} cells and was left out")
                        continue
                    visuals.append(v)
                    continue
                path, reason = resolve(v[1]) if resolve else (None, "pictures are not available here")
                if path is None:
                    warnings.append(f"slide {n}: picture {v[1]!r} left out: {reason}")
                    continue
                try:
                    visuals.append(("image",) + _image_stream(path))
                except Exception as e:
                    warnings.append(f"slide {n}: picture {path.name} could not be read ({e.__class__.__name__})")
            if s.paras and visuals:
                text_w = width * 0.48
                fits = _draw_text(slide, s.paras, MARGIN, top, text_w, height)
                vis_left, vis_w = MARGIN + text_w + GAP, width - text_w - GAP
            else:
                fits = _draw_text(slide, s.paras, MARGIN, top, width, height) if s.paras else True
                vis_left, vis_w = MARGIN, width
            if not fits:
                warnings.append(f"slide {n} has too much text even at {BODY_SIZES[-1]} pt; split it into two")
            if visuals:
                each = (height - GAP * (len(visuals) - 1)) / len(visuals)
                for k, v in enumerate(visuals):
                    vtop = top + k * (each + GAP)
                    if v[0] == "table":
                        _draw_table(slide, v[1], v[2], vis_left, vtop, vis_w, each)
                    else:
                        _draw_image(slide, v[1], v[2], vis_left, vtop, vis_w, each)
        if s.notes:
            slide.notes_slide.notes_text_frame.text = "\n".join(s.notes)
    return prs, warnings


def write_pptx(markdown: str, path: Path, overwrite: bool = False,
               resolve: ImageResolver | None = None) -> tuple[str | None, str]:
    if not markdown.strip():
        return None, "markdown is empty"
    if len(markdown) > MAX_MARKDOWN_CHARS:
        return None, f"the text is too long (over {MAX_MARKDOWN_CHARS} characters)"
    reason = _prepare_target(path, overwrite, (".pptx",))
    if reason:
        return None, reason
    slides = parse_slides(markdown)
    if not slides:
        return None, "no slides: start each slide with a # or ## heading"
    if len(slides) > MAX_SLIDES:
        return None, f"more than {MAX_SLIDES} slides"
    prs, warnings = build(slides, resolve)
    try:
        backup = _atomic_save(path, lambda tmp: prs.save(str(tmp)), overwrite)
    except OSError as e:
        return None, f"writing failed ({e.__class__.__name__}: {e.strerror or e})"
    extra = f" Copy of the previous file: {backup}." if backup else ""
    notes = (" Warnings: " + "; ".join(warnings) + ".") if warnings else ""
    return f"Done: created the presentation {path} (slides: {len(slides)}).{extra}{notes}", ""
