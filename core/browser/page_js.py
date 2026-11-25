"""JavaScript run in the page by browser_host.py (in an isolated world: the page's own scripts cannot see or change it).

SNAPSHOT numbers the interactive elements (attribute data-sai-ref) and returns them with the page text;
the model then clicks and types by these numbers. MARKS draws the numbers over the page for a screenshot.
"""

# Elements the model may want to click or type into. A non-semantic element (onclick, a role) inside an already
# numbered one is skipped: a link with a span inside is one target, not two.
_SELECTOR = ("a[href], button, input, select, textarea, summary, [role=button], [role=link], [role=checkbox], "
             "[role=radio], [role=tab], [role=menuitem], [role=option], [role=switch], [role=combobox], "
             "[role=textbox], [role=searchbox], [contenteditable=''], [contenteditable=true], [onclick]")

SNAPSHOT = r"""
(function () {
  const SEL = %SELECTOR%;
  const SEMANTIC = /^(A|BUTTON|INPUT|SELECT|TEXTAREA|SUMMARY)$/;
  document.querySelectorAll('[data-sai-ref]').forEach(e => e.removeAttribute('data-sai-ref'));
  const vw = window.innerWidth, vh = window.innerHeight;
  const out = [];
  let n = 0;
  for (const el of document.querySelectorAll(SEL)) {
    if (el.type === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || Number(st.opacity) === 0) continue;
    if (!SEMANTIC.test(el.tagName) && el.parentElement && el.parentElement.closest('[data-sai-ref]')) continue;
    n += 1;
    el.setAttribute('data-sai-ref', String(n));
    const tag = el.tagName.toLowerCase();
    let name = el.getAttribute('aria-label') || el.getAttribute('alt') || el.getAttribute('title') || '';
    if (!name && el.labels && el.labels.length) name = el.labels[0].innerText || '';
    if (!name) name = (el.innerText || '').trim();
    if (!name) name = el.getAttribute('placeholder') || el.getAttribute('name') || '';
    if (!name && tag === 'input' && /^(submit|button|reset)$/.test(el.type)) name = el.value || '';
    if (!name) { const img = el.querySelector && el.querySelector('img[alt]'); if (img) name = img.getAttribute('alt'); }
    let value = null;
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      value = el.type === 'password' ? (el.value ? '(filled)' : '') : String(el.value || '');
    }
    out.push({
      ref: n, tag: tag, role: el.getAttribute('role') || '', type: el.getAttribute('type') || '',
      name: name.replace(/\s+/g, ' ').trim().slice(0, 90),
      value: value === null ? null : value.slice(0, 90),
      placeholder: el.getAttribute('placeholder') || '',
      checked: (el.type === 'checkbox' || el.type === 'radio') ? !!el.checked : null,
      disabled: !!el.disabled,
      href: tag === 'a' ? (el.getAttribute('href') || '').slice(0, 120) : '',
      x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
      left: Math.round(r.left), top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height),
      in_view: r.bottom > 0 && r.right > 0 && r.top < vh && r.left < vw
    });
    if (n >= 500) break;
  }
  const doc = document.documentElement;
  const focused = document.activeElement && document.activeElement.getAttribute('data-sai-ref');
  return {
    url: location.href, title: document.title, vw: vw, vh: vh,
    sx: Math.round(window.scrollX), sy: Math.round(window.scrollY),
    sh: Math.round(Math.max(doc.scrollHeight, document.body ? document.body.scrollHeight : 0)),
    focused: focused ? Number(focused) : null,
    elements: out, text: document.body ? (document.body.innerText || '').slice(0, 300000) : ''
  };
})()
""".replace("%SELECTOR%", repr(_SELECTOR))

# Numbers over the elements in view, for a screenshot (removed right after it with UNMARK).
MARKS = r"""
(function (items) {
  let box = document.getElementById('__sai_marks');
  if (box) box.remove();
  box = document.createElement('div');
  box.id = '__sai_marks';
  box.style.cssText = 'position:fixed;left:0;top:0;width:0;height:0;z-index:2147483647;pointer-events:none;';
  for (const it of items) {
    const frame = document.createElement('div');
    frame.style.cssText = 'position:fixed;border:1px solid rgba(230,0,120,.85);border-radius:2px;' +
      'left:' + it.left + 'px;top:' + it.top + 'px;width:' + it.w + 'px;height:' + it.h + 'px;';
    const tag = document.createElement('div');
    tag.textContent = String(it.ref);
    tag.style.cssText = 'position:fixed;background:#e60078;color:#fff;font:bold 11px/13px Arial,sans-serif;' +
      'padding:0 3px;border-radius:3px;left:' + Math.max(0, it.left - 1) + 'px;top:' + Math.max(0, it.top - 13) + 'px;';
    box.appendChild(frame);
    box.appendChild(tag);
  }
  (document.body || document.documentElement).appendChild(box);
  return items.length;
})(%ITEMS%)
"""

UNMARK = "(function(){const b=document.getElementById('__sai_marks'); if (b) b.remove(); return true;})()"

# The centre of a numbered element after scrolling it into view; null if the number is gone (the page changed).
LOCATE = r"""
(function (ref) {
  const el = document.querySelector('[data-sai-ref="' + ref + '"]');
  if (!el) return null;
  el.scrollIntoView({block: 'center', inline: 'center'});
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          tag: el.tagName.toLowerCase(), name: (el.getAttribute('aria-label') || el.innerText || el.value || '')
          .replace(/\s+/g, ' ').trim().slice(0, 60)};
})(%REF%)
"""

# A short red dot where the agent clicks: the user sees what is happening.
CLICK_DOT = r"""
(function (x, y) {
  const d = document.createElement('div');
  d.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;width:22px;height:22px;border-radius:50%;' +
    'border:3px solid #ff2a2a;background:rgba(255,42,42,.25);left:' + (x - 11) + 'px;top:' + (y - 11) + 'px;' +
    'transition:opacity .9s ease-out,transform .9s ease-out;';
  (document.body || document.documentElement).appendChild(d);
  setTimeout(() => { d.style.opacity = '0'; d.style.transform = 'scale(1.8)'; }, 50);
  setTimeout(() => d.remove(), 1100);
  return true;
})(%X%, %Y%)
"""

SCROLL_STATE = ("(function(){const d=document.documentElement; return {sx: Math.round(scrollX), sy: Math.round(scrollY), "
                "vh: innerHeight, sh: Math.round(Math.max(d.scrollHeight, document.body ? document.body.scrollHeight : 0))};})()")


def marks(items: list[dict]) -> str:
    import json
    slim = [{k: it[k] for k in ("ref", "left", "top", "w", "h")} for it in items]
    return MARKS.replace("%ITEMS%", json.dumps(slim))


def locate(ref: int) -> str:
    return LOCATE.replace("%REF%", str(int(ref)))


def click_dot(x: int, y: int) -> str:
    return CLICK_DOT.replace("%X%", str(int(x))).replace("%Y%", str(int(y)))
