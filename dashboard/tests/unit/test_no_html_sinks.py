"""The dashboard JS has no HTML string sink at all.
Markup is built only by QW.setSafeHTML(el, html`...`), which parses the
templates' literal text and inserts every interpolated value as a text node
or attribute value through the DOM. A new innerHTML, outerHTML,
insertAdjacentHTML or document.write anywhere fails here.
"""
import re
from pathlib import Path
STATIC = Path(__file__).resolve().parents[2] / "app" / "static"
SINK = re.compile(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write")
def test_the_static_scripts_are_scanned():
    assert {p.name for p in STATIC.glob("*.js")} >= {"qw_components.js", "quotawarden.js"}
def test_no_html_sinks():
    hits = [(p.name, m.group(0)) for p in sorted(STATIC.glob("*.js")) for m in SINK.finditer(p.read_text())]
    assert hits == []
def test_set_safe_html_builds_dom_from_literal_template_text():
    text = (STATIC / "qw_components.js").read_text()
    body = re.search(r"function setSafeHTML\(el, v\) \{.*?\n    \}\n", text, re.S).group(0)
    assert "el.textContent = String(v == null ? '' : v);" in body
    assert "importNode(parsed(markTemplate(parts.lits)" in body and "fill(frag, parts.vals" in body
    assert "createTextNode(vals[" in text
def test_no_nosemgrep_comments():
    assert sum(p.read_text().count("nosemgrep") for p in STATIC.glob("*.js")) == 0
