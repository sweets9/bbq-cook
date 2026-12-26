"""Every URL in the PWA must be relative.

Behind Home Assistant ingress the app is served under a prefix
(/api/hassio_ingress/<token>/), so "/api/state" or "/static/x.svg" would hit Home
Assistant instead of this app. This scans every html/js/css/webmanifest file in
bbq/static (vendored libraries excluded) for absolute URLs:

* a string literal (' " `) that starts with "/" followed by a path character
  ("/api", '/static', `/x`, "//cdn...");
* CSS url(/...) / url("/...");
* HTML attributes (href, src, action, ...) whose value starts with "/";
* manifest values starting with "/" (start_url, scope, icon src).

Regex literals (/^#\\/?/), "//" comments, closing tags ("</div>") and "/" used as a
plain separator (h.split("/")) are not URLs and are not flagged.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "bbq_cook" / "bbq" / "static"
EXTS = {".html", ".js", ".css", ".webmanifest"}

# a quote, then "/" and a path char (or a second "/" for protocol-relative URLs)
STRING_ABS = re.compile(r"""(?P<q>["'`])/[A-Za-z0-9_.~%$/-]""")
CSS_URL_ABS = re.compile(r"""url\(\s*["']?/""", re.I)
HTML_ATTR_ABS = re.compile(r"""\b(?:href|src|action|formaction|poster|data|content|manifest|srcset)\s*=\s*["']?/""", re.I)


def files() -> list[Path]:
    return sorted(p for p in STATIC.rglob("*") if p.suffix in EXTS and "vendor" not in p.relative_to(STATIC).parts)


def strip_comments(text: str) -> str:
    """Blank out /* */, <!-- --> and // line comments (keeping line numbers): prose in a
    comment may quote an example path. A // only starts a comment at the start of a
    line or after whitespace, so "http://" inside a string is kept."""
    keep_lines = lambda m: "\n" * m.group(0).count("\n")
    text = re.sub(r"/\*.*?\*/", keep_lines, text, flags=re.S)
    text = re.sub(r"<!--.*?-->", keep_lines, text, flags=re.S)
    return re.sub(r"(^|\s)//[^\n]*", lambda m: m.group(1), text, flags=re.M)


def absolute_urls(text: str, suffix: str) -> list[str]:
    hits: list[str] = []

    def add(m: re.Match) -> None:
        line = text.count("\n", 0, m.start()) + 1
        hits.append(f"line {line}: {text[max(0, m.start() - 20):m.end() + 30].strip()!r}")

    if suffix == ".webmanifest":
        def walk(v):
            if isinstance(v, str) and v.startswith("/"):
                hits.append(f"manifest value {v!r}")
            elif isinstance(v, dict):
                for x in v.values():
                    walk(x)
            elif isinstance(v, list):
                for x in v:
                    walk(x)
        walk(json.loads(text))
        return hits
    text = strip_comments(text)
    for m in STRING_ABS.finditer(text):
        add(m)
    for m in CSS_URL_ABS.finditer(text):
        add(m)
    if suffix == ".html":
        for m in HTML_ATTR_ABS.finditer(text):
            add(m)
    return hits


@pytest.mark.parametrize("snippet", [
    'fetch("/api/state")', "href='/static/x.svg'", "const u = `/x`;", 'src="//cdn.example.com/a.js"',
    "background: url(/static/i.png)", 'background: url("/static/i.png")', "<a href=/help>",
    "api(`/api/cooks/${id}`)",
])
def test_detector_flags_absolute(snippet):
    assert absolute_urls(snippet, ".html"), snippet


@pytest.mark.parametrize("snippet", [
    'fetch("api/state")', '<link href="static/style.css">', "const re = /^#\\/?/;", "// a comment",
    "/* block */", "</div></section>", 'h.split("/")', "want += \"/\";", "x.replace(/[&<>\"']/g, f)",
    "if (!/\\/$/.test(want))", "`api/cooks/${id}/photos`", 'url("static/i.png")', "a / b",
    '/* served at "/" or under ("/api/hassio_ingress/<token>/") */', '<!-- e.g. "/api/x" -->',
    '  // fetch("/api/state") was absolute', 'const u = "http://homeassistant.local:8123";',
])
def test_detector_ignores_relative_and_non_urls(snippet):
    assert not absolute_urls(snippet, ".html"), snippet


def test_manifest_detector():
    assert absolute_urls('{"start_url": "/"}', ".webmanifest")
    assert not absolute_urls('{"start_url": "./", "icons": [{"src": "static/i.png"}]}', ".webmanifest")


def test_static_files_found():
    names = {p.name for p in files()}
    assert {"index.html", "app.js", "style.css", "help.js", "sw.js", "manifest.webmanifest"} <= names
    assert not any("vendor" in p.parts for p in files())


@pytest.mark.parametrize("path", files(), ids=lambda p: str(p.relative_to(STATIC)))
def test_no_absolute_urls(path: Path):
    hits = absolute_urls(path.read_text(encoding="utf-8"), path.suffix)
    assert not hits, f"absolute URL(s) in {path.relative_to(STATIC)} (must be relative for HA ingress):\n" + "\n".join(hits)
