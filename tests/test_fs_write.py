"""fs_write on the real MCP server: encodings, BOM, line breaks, code fences, overwrite/append, syntax warnings, refusals."""
import sys, pathlib, tempfile
from core import db
from core.mcp_manager import load_config
from core.textfile import strip_fence
from model_view import McpManager  # errors with the prefix, as the model sees them

ok_all = True
def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))

tmp = pathlib.Path(tempfile.mkdtemp()); db.DB_PATH = tmp / "fswrite.db"
root = tmp / "proj"; root.mkdir(); db.add_root(str(root))
m = McpManager(); m.connect_all(load_config(tmp / "mcp.json", db.DB_PATH))
def call(**a): return m.call("toolbox", "fs_write", a, 60)[0]
tools = {t.name: t for t in m.all_tools()}
check("fs_write is a write tool (it will ask)", "fs_write" in tools and not tools["fs_write"].read_only)

# ---- new files: encoding and line breaks by type ----
PY = 'def hello(name):\n    print(f"Hi, {name}! \\n done")\n\nhello("мир")'
p = root / "app.py"
t = call(path=str(p), content=PY)
raw = p.read_bytes()
check("py: created, UTF-8 without BOM, LF", t.startswith("Done: created") and "UTF-8" in t and "LF" in t
      and not raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in raw, t)
check("py: text exactly as sent (quotes, \\n in a string, Cyrillic) plus a final newline",
      raw.decode("utf-8") == PY + "\n", raw)
check("py: no syntax warning for valid code", "Warning" not in t, t)

PS = "$name = 'Мир'\nWrite-Host \"Hello, $name\" `\n  -ForegroundColor Green\n"
s = root / "run.ps1"
t = call(path=str(s), content=PS)
raw = s.read_bytes()
check("ps1: UTF-8 with BOM and CRLF", raw.startswith(b"\xef\xbb\xbf") and raw.count(b"\r\n") == 3 and b"\n" not in raw.replace(b"\r\n", b"")
      and "BOM" in t and "CRLF" in t, t)
check("ps1: $ and backticks are not touched", raw[3:].decode("utf-8") == PS.replace("\n", "\r\n"))

h = root / "web" / "index.html"
t = call(path=str(h), content="<!doctype html>\r\n<p>Привет</p>")
check("html: missing folders created, CRLF from the model turned into LF", h.read_bytes() == "<!doctype html>\n<p>Привет</p>\n".encode(), t)

c = root / "go.cmd"
t = call(path=str(c), content="@echo off\necho Привет")
check("cmd: CRLF and a warning about non-ASCII", c.read_bytes().count(b"\r\n") == 2 and "chcp 65001" in t, t)

# ---- code fences ----
f = root / "fenced.py"
t = call(path=str(f), content="```python\nx = 1\nprint(x)\n```")
check("a fence around the whole file is removed", f.read_text(encoding="utf-8") == "x = 1\nprint(x)\n", f.read_text(encoding="utf-8"))
check("strip_fence: two blocks stay as they are", strip_fence("```\na\n```\ntext\n```\nb\n```") == "```\na\n```\ntext\n```\nb\n```")
md = root / "readme.md"
call(path=str(md), content="```\ncode\n```")
check("md: a fence is content, kept", md.read_text(encoding="utf-8") == "```\ncode\n```\n")

# ---- syntax warnings ----
b = root / "bad.py"
t = call(path=str(b), content="def f(:\n    pass\n")
check("py: a syntax error is a warning, the file is written", t.startswith("Done") and "syntax error at line 1" in t and b.exists(), t)
j = root / "conf.json"
t = call(path=str(j), content='{"a": 1,}')
check("json: invalid JSON is a warning", t.startswith("Done") and "invalid JSON" in t, t)
t = call(path=str(root / "ok.json"), content='{"a": [1, 2]}')
check("json: valid JSON, no warning", "Warning" not in t, t)

# ---- overwrite / append ----
before = p.read_bytes()
t = call(path=str(p), content="x = 2")
check("an existing file is not overwritten", t.startswith("ERROR") and "overwrite=true" in t and p.read_bytes() == before, t)
t = call(path=str(p), content="x = 2", overwrite=True)
check("overwrite: replaced, the old one in .bak", t.startswith("Done: replaced") and (root / "app.py.bak").read_bytes() == before
      and p.read_text(encoding="utf-8") == "x = 2\n", t)
call(path=str(p), content="x = 3", overwrite=True)
check("the second backup goes to .bak.1", (root / "app.py.bak.1").exists() and (root / "app.py.bak").read_bytes() == before)

old = root / "legacy.txt"; old.write_bytes("строка один\r\nстрока два\r\n".encode("cp1251"))
t = call(path=str(old), content="новая строка\nещё одна", overwrite=True)
check("overwrite keeps cp1251 and CRLF of the existing file", old.read_bytes() == "новая строка\r\nещё одна\r\n".encode("cp1251") and "cp1251" in t, t)
t = call(path=str(old), content="третья", append=True)
check("append keeps the encoding and line breaks", old.read_bytes() == "новая строка\r\nещё одна\r\nтретья\r\n".encode("cp1251"), old.read_bytes())
t = call(path=str(old), content="emoji 😀", append=True)
check("a character cp1251 cannot store: refused, the file intact", t.startswith("ERROR") and "cp1251" in t
      and old.read_bytes().endswith("третья\r\n".encode("cp1251")), t)

t = call(path=str(s), content="Write-Host 'два'", append=True)
raw = s.read_bytes()
check("append to a BOM file: one BOM only", raw.count(b"\xef\xbb\xbf") == 1 and raw.endswith("Write-Host 'два'\r\n".encode()), raw[-30:])

nl = root / "nonl.txt"; nl.write_bytes(b"no newline")
call(path=str(nl), content="next", append=True)
check("append after a last line without a newline starts a new line", nl.read_bytes() == b"no newline\nnext\n", nl.read_bytes())
t = call(path=str(root / "fresh.txt"), content="first", append=True)
check("append to a missing file creates it", t.startswith("Done: created") and (root / "fresh.txt").read_text() == "first\n", t)

e = root / "enc.txt"
t = call(path=str(e), content="Привет", encoding="cp1251")
check("encoding=cp1251 for a new file", e.read_bytes() == "Привет\n".encode("cp1251"), t)
t = call(path=str(root / "bom.txt"), content="x", encoding="utf-8-bom")
check("encoding=utf-8-bom", (root / "bom.txt").read_bytes() == b"\xef\xbb\xbfx\n", t)

# ---- refusals ----
check("overwrite and append together", "not both" in call(path=str(p), content="y", overwrite=True, append=True))
check("an unknown encoding", "unknown encoding" in call(path=str(root / "u.txt"), content="y", encoding="koi8-r"))
check("a .docx points to docx_write", "docx_write" in call(path=str(root / "a.docx"), content="y"))
check("a binary format", call(path=str(root / "a.png"), content="y").startswith("ERROR"))
(root / "dir.txt").mkdir(); check("a folder", "folder" in call(path=str(root / "dir.txt"), content="y"))
check("a service folder", "service" in call(path=str(root / ".git" / "config"), content="y") and not (root / ".git").exists())
check("an empty path", "empty" in call(path="  ", content="y"))
u16 = root / "u16.txt"; u16.write_bytes("hi".encode("utf-16"))
check("UTF-16 is not overwritten without encoding", "encoding" in call(path=str(u16), content="y", overwrite=True) and u16.read_bytes() == "hi".encode("utf-16"))
t = call(path=str(u16), content="y", overwrite=True, encoding="utf-8")
check("... and is with an explicit encoding", t.startswith("Done") and u16.read_bytes() == b"y\n", t)
rel = call(path="rel/notes.txt", content="relative")
check("a relative path starts from the first allowed folder", rel.startswith("Done") and (root / "rel" / "notes.txt").exists(), rel)
check("no temporary files left", not list(root.rglob("*.sai-tmp")))

m.shutdown()
print("ALL OK" if ok_all else "SOME FAILED")
