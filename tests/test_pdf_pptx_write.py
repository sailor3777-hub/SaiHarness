"""pdf_write / pptx_write on the real MCP server: content, pictures, notes, overwriting, refusals.
The PDF is really printed by Qt WebEngine (pdf_render.py): the test is in the offline suite but takes a few seconds."""
import os, sys, pathlib, tempfile
from core import db, docs
from core.mcp_manager import load_config
from model_view import McpManager  # errors with the prefix, as the model sees them

ok_all = True
def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))

tmp = pathlib.Path(tempfile.mkdtemp()); db.DB_PATH = tmp / "office2.db"
os.environ["SAI_IMAGES_DIR"] = str(tmp / "images")   # the MCP server subprocess looks for data/images pictures there
root = tmp / "proj"; root.mkdir(); db.add_root(str(root))
outside = tmp / "outside"; outside.mkdir()
(tmp / "images").mkdir()

from PIL import Image
Image.new("RGB", (320, 200), (40, 160, 90)).save(root / "chart.png")
Image.new("RGB", (100, 100), (200, 50, 50)).save(tmp / "images" / "gen.webp")
Image.new("RGB", (50, 50), (0, 0, 0)).save(outside / "secret.png")

m = McpManager(); m.connect_all(load_config(tmp / "mcp.json", db.DB_PATH))
def call(tool, **a): return m.call("toolbox", tool, a, 120)[0]
tools = {t.name: t for t in m.all_tools()}
check("both tools exist and write (they will ask)", not tools["pdf_write"].read_only and not tools["pptx_write"].read_only)

# ---------------------------------------------------------------- PDF
MD = """# Quarterly report

A paragraph with **bold**, *italic* and `code`, a link [site](https://example.com).
Кириллица тоже: Отчёт готов.

<script>alert("raw html stays text")</script>

- item one
  - nested
1. first

| Name | Amount |
|------|--------|
| Anna | 10 |

> a quote

```
print("code")
```

![chart](chart.png)
![missing](nope.png)
![secret](""" + str(outside / "secret.png").replace("\\", "/") + """)
![web](https://example.com/a.png)
"""
p = root / "report.pdf"
t = call("pdf_write", path=str(p), markdown=MD)
check("pdf created", t.startswith("Done") and p.exists() and p.read_bytes()[:5] == b"%PDF-", t)
check("missing / outside / web pictures are reported", "nope.png" in t and "secret" in t and "internet" in t, t)
check("the chart picture is not in the warnings", "chart.png" not in t, t)
text, reason = docs.read_document(str(p))
check("read back through docs", text is not None and reason == "", reason)
for piece in ("Quarterly report", "bold", "item one", "nested", "Anna", "a quote", 'print("code")', "Отчёт готов"):
    check(f"text in the PDF: {piece}", piece in (text or ""), (text or "")[:400])
check("raw HTML is shown as text, not run", "raw html stays text" in (text or ""), (text or "")[:400])
from pypdf import PdfReader
r = PdfReader(str(p))
check("the title is the first heading", (r.metadata or {}).get("/Title") == "Quarterly report", r.metadata)
check("one picture is embedded", sum(len(pg.images) for pg in r.pages) == 1, [len(pg.images) for pg in r.pages])
check("no temporary files left", [x.name for x in root.iterdir() if x.name.endswith(".sai-tmp")] == [])

before = p.read_bytes()
t = call("pdf_write", path=str(p), markdown="# New")
check("pdf: an existing file is not overwritten", t.startswith("ERROR") and "overwrite" in t and p.read_bytes() == before, t)
t = call("pdf_write", path=str(p), markdown="# New", overwrite=True)
check("pdf: overwrite=true keeps .bak", t.startswith("Done") and (root / "report.pdf.bak").read_bytes() == before, t)
check("pdf: not .pdf", call("pdf_write", path=str(root / "a.txt"), markdown="x").startswith("ERROR"))
check("pdf: empty markdown", "empty" in call("pdf_write", path=str(root / "e.pdf"), markdown=" "))
rel = call("pdf_write", path="sub/rel.pdf", markdown="# Relative")
check("pdf: relative path from the first allowed folder, folders created", rel.startswith("Done") and (root / "sub" / "rel.pdf").exists(), rel)
gen = call("pdf_write", path=str(root / "gen.pdf"), markdown="# Generated\n\n![g](gen.webp)")
check("pdf: a picture from data/images by name", gen.startswith("Done") and "Warnings" not in gen, gen)

# ---------------------------------------------------------------- PowerPoint
DECK = """# Quarterly report

Team SaiHarness, November

## Results

- Revenue up **12%**
- New clients: 34
  - corporate: 9
- Churn down to *3%*

Notes: Mention the corporate clients separately.
- and the churn

## Numbers

1. September
2. October

| Month | Revenue |
|-------|---------|
| Sep | 1.2 |
| Oct | 1.4 |

## Picture

![chart](chart.png)
![gen](gen.webp)

---

A slide without a title.

```
print("code")
```
"""
x = root / "deck.pptx"
t = call("pptx_write", path=str(x), markdown=DECK)
check("pptx created", t.startswith("Done") and "slides: 5" in t and x.exists(), t)
check("pptx: no warnings", "Warnings" not in t, t)
from pptx import Presentation
from pptx.util import Inches
prs = Presentation(str(x))
slides = list(prs.slides)
check("16:9", abs(prs.slide_width - Inches(13.333)) < Inches(0.01) and prs.slide_height == Inches(7.5))
check("5 slides", len(slides) == 5, len(slides))
def texts(s): return " ".join(sh.text_frame.text for sh in s.shapes if sh.has_text_frame)
check("title slide: title and subtitle", slides[0].shapes.title.text == "Quarterly report" and "Team SaiHarness" in texts(slides[0]), texts(slides[0]))
check("slide titles", [s.shapes.title.text if s.shapes.title else "" for s in slides[1:]] == ["Results", "Numbers", "Picture", ""])
check("bullets with formatting", "Revenue up 12%" in texts(slides[1]) and "corporate: 9" in texts(slides[1]), texts(slides[1]))
bold = [r for sh in slides[1].shapes if sh.has_text_frame for pp in sh.text_frame.paragraphs for r in pp.runs if r.font.bold]
check("bold is really bold", any(r.text == "12%" for r in bold), [r.text for r in bold])
check("nested bullet one level down", any(pp.level == 0 and "corporate" in "".join(r.text for r in pp.runs)
      for sh in slides[1].shapes if sh.has_text_frame for pp in sh.text_frame.paragraphs))
notes = slides[1].notes_slide.notes_text_frame.text if slides[1].has_notes_slide else ""
check("notes go to the speaker notes", "Mention the corporate clients separately." in notes and "and the churn" in notes, notes)
check("notes are not on the slide", "Mention" not in texts(slides[1]) and "churn\n" not in texts(slides[1]))
tables = [sh for sh in slides[2].shapes if sh.has_table]
check("a real table", len(tables) == 1 and tables[0].table.cell(2, 1).text == "1.4", [sh.shape_type for sh in slides[2].shapes])
check("numbered list text next to the table", "September" in texts(slides[2]))
pics = [sh for sh in slides[3].shapes if sh.shape_type == 13]
check("two pictures (webp converted)", len(pics) == 2, len(pics))
check("pictures inside the slide", all(sh.left >= 0 and sh.top >= 0 and sh.left + sh.width <= prs.slide_width
                                       and sh.top + sh.height <= prs.slide_height for sh in pics))
check("code on the untitled slide", 'print("code")' in texts(slides[4]) and "without a title" in texts(slides[4]))

crowded = "## Many\n\n" + "\n".join(f"- point number {i} with quite a lot of words to fill the line up nicely" for i in range(60))
t = call("pptx_write", path=str(root / "crowded.pptx"), markdown=crowded)
check("an overfull slide is reported", t.startswith("Done") and "too much text" in t, t)
t = call("pptx_write", path=str(root / "pics.pptx"), markdown="## P\n\n![s](" + str(outside / "secret.png").replace("\\", "/") + ")")
check("a picture outside the allowed folders is left out", "left out" in t and "outside" in t.lower(), t)

before = x.read_bytes()
t = call("pptx_write", path=str(x), markdown="# New")
check("pptx: an existing file is not overwritten", t.startswith("ERROR") and x.read_bytes() == before, t)
t = call("pptx_write", path=str(x), markdown="# New", overwrite=True)
check("pptx: overwrite=true keeps .bak", t.startswith("Done") and (root / "deck.pptx.bak").read_bytes() == before, t)
check("pptx: not .pptx", call("pptx_write", path=str(root / "a.ppt"), markdown="# x").startswith("ERROR"))
check("pptx: empty markdown", "empty" in call("pptx_write", path=str(root / "e.pptx"), markdown=""))
check("no file is created on refusal", not (root / "e.pptx").exists() and not (root / "e.pdf").exists())

m.shutdown()
print("ALL OK" if ok_all else "SOME FAILED")
