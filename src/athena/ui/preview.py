"""Live previews of what the agents build: the parts of their replies that can run, and the sandbox they run in.

Pure functions, no Streamlit (the panel is ``preview_panel``). Only fenced code in the agents' replies is
previewed (specialist reports and answers, never the user's task or messages). HTML, SVG, CSS and JavaScript become
``web`` artifacts that run in a sandboxed frame; every other language is a ``code`` artifact that is shown and never
executed.

The sandbox (``build_sandbox_document``): Streamlit's own component frame allows same-origin access, so the model's
page never runs in it directly. The component gets an outer document with no script of its own, a strict Content
Security Policy, and one inner ``<iframe sandbox="allow-scripts">`` whose ``srcdoc`` is the page, attribute-escaped.
The inner frame has an opaque origin (no access to the console, its cookies or storage), cannot navigate the top
window, open popups or submit forms, and inherits the policy, so it cannot load or send anything over the network.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from athena.ui import format as fmt

PREVIEWABLE = frozenset({"html", "htm", "svg", "css", "js", "javascript"})
# Larger pages are not run live (the browser would have to parse them on every rerun); they can still be downloaded.
MAX_PREVIEW_CHARS = 200_000
SANDBOX = "allow-scripts"  # never add allow-same-origin, allow-top-navigation, allow-popups or allow-forms
SANDBOX_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
    "font-src data:; media-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'"
)
FINISHED = frozenset({"completed", "rejected", "failed"})

_ALIASES = {"htm": "html", "js": "javascript"}
_PAGE_START = re.compile(r"\s*<(?:!doctype\s+html|html[\s>])", re.IGNORECASE)
_SVG_START = re.compile(r"\s*<svg[\s>]", re.IGNORECASE)
_DOCTYPE = re.compile(r"^\s*<!doctype[^>]*>", re.IGNORECASE)
_HEAD_END = re.compile(r"</head\s*>", re.IGNORECASE)
_BODY_END = re.compile(r"</body\s*>", re.IGNORECASE)
_HTML_END = re.compile(r"</html\s*>", re.IGNORECASE)
_SCRIPT_CLOSE = re.compile(r"</(script)", re.IGNORECASE)
_STYLE_CLOSE = re.compile(r"</(style)", re.IGNORECASE)
_SVG_STYLE = "<style>body{margin:0;min-height:100vh;display:grid;place-items:center}</style>\n"


@dataclass(frozen=True)
class PreviewArtifact:
    """Something the agents produced. ``web``: ``source`` is the page that runs (with the reply's CSS and JS merged
    in). ``code``: ``source`` is the code as written. ``message_index`` counts the model replies on the page."""

    kind: Literal["web", "code"]
    language: str
    source: str
    title: str
    message_index: int
    too_large: bool = False


# Extraction ----------------------------------------------------------------------------------------------
def _language(segment: fmt.Segment) -> str:
    tag = segment.language.lower()
    tag = _ALIASES.get(tag, tag)
    if not tag and _PAGE_START.match(segment.content):
        return "html"
    if not tag and _SVG_START.match(segment.content):
        return "svg"
    return tag


def _style(styles: Sequence[str]) -> str:
    css = "\n".join(_STYLE_CLOSE.sub(r"<\\/\1", s) for s in styles)
    return f"<style>\n{css}\n</style>\n" if styles else ""


def _script(scripts: Sequence[str]) -> str:
    js = "\n".join(_SCRIPT_CLOSE.sub(r"<\\/\1", s) for s in scripts)
    return f"\n<script>\n{js}\n</script>" if scripts else ""


def _insert_before(source: str, pattern: re.Pattern[str], text: str, *, last: bool) -> str | None:
    matches = list(pattern.finditer(source))
    if not matches:
        return None
    at = (matches[-1] if last else matches[0]).start()
    return source[:at] + text + source[at:]


def _merge(page: str, styles: Sequence[str], scripts: Sequence[str]) -> str:
    """The reply's CSS goes at the end of the head and its JavaScript at the end of the body."""
    style, script = _style(styles), _script(scripts)
    if style:
        merged = _insert_before(page, _HEAD_END, style, last=False)
        if merged is None:
            doctype = _DOCTYPE.match(page)
            merged = page[: doctype.end()] + "\n" + style + page[doctype.end():] if doctype else style + page
        page = merged
    if script:
        page = (_insert_before(page, _BODY_END, script + "\n", last=True)
                or _insert_before(page, _HTML_END, script + "\n", last=True)
                or page + script)
    return page


def _page(body: str, styles: Sequence[str] = (), scripts: Sequence[str] = (), head: str = "") -> str:
    """A minimal page around a lone SVG, CSS or JavaScript block."""
    return ("<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"{head}{_style(styles)}</head>\n<body>\n{body}{_script(scripts)}\n</body>\n</html>")


def _artifact(kind: Literal["web", "code"], language: str, source: str, title: str, index: int) -> PreviewArtifact:
    return PreviewArtifact(kind=kind, language=language, source=source, title=title, message_index=index,
                           too_large=len(source) > MAX_PREVIEW_CHARS)


def _titles(*parts: tuple[str, bool]) -> str:
    return " + ".join(name for name, present in parts if present)


def extract_artifacts(text: str, message_index: int) -> tuple[PreviewArtifact, ...]:
    """The artifacts in one model reply, in the order they appear. An unclosed fence (a reply cut off mid-block)
    and empty blocks are skipped. The reply's CSS and JavaScript blocks are merged into its first HTML block; with
    no HTML block they share one minimal page."""
    blocks = [(_language(s), s.content) for s in fmt.split_code_blocks(text) if s.kind == "code" and s.closed]
    styles = [code for language, code in blocks if language == "css"]
    scripts = [code for language, code in blocks if language == "javascript"]
    has_page = any(language == "html" for language, _ in blocks)
    artifacts: list[PreviewArtifact] = []
    merged = False
    for language, code in blocks:
        if language == "html" and not merged:
            merged = True
            title = _titles(("HTML", True), ("CSS", bool(styles)), ("JavaScript", bool(scripts)))
            artifacts.append(_artifact("web", "html", _merge(code, styles, scripts), title, message_index))
        elif language == "html":
            artifacts.append(_artifact("web", "html", code, "HTML", message_index))
        elif language == "svg":
            artifacts.append(_artifact("web", "svg", _page(code, head=_SVG_STYLE), "SVG", message_index))
        elif language in ("css", "javascript"):
            if not has_page and not merged:
                merged = True
                title = _titles(("CSS", bool(styles)), ("JavaScript", bool(scripts)))
                artifacts.append(_artifact("web", language, _page("", styles, scripts), title, message_index))
        else:
            artifacts.append(_artifact("code", language, code, fmt.code_language(language)[1], message_index))
    return tuple(artifacts)


def model_replies(detail: dict[str, Any], turns: list[dict[str, Any]]) -> list[str]:
    """The model's text on a run page, in the order views/run.py shows it: each turn's specialist report, earlier
    answers, then the final answer. The user's task and messages are never included."""
    replies: list[str] = []
    finished = detail.get("status") in FINISHED
    for index, turn in enumerate(turns):
        if turn.get("role") == "user":
            continue
        report = fmt.last_report(turn.get("events") or [])
        if report:
            replies.append(report)
        if turn.get("answer") and not (index == len(turns) - 1 and finished):
            replies.append(turn["answer"])
    if detail.get("status") in ("completed", "rejected") and detail.get("final_answer"):
        replies.append(detail["final_answer"])
    return replies


def collect_artifacts(replies: Sequence[str]) -> tuple[PreviewArtifact, ...]:
    return tuple(artifact for index, text in enumerate(replies) for artifact in extract_artifacts(text, index))


# The sandbox ---------------------------------------------------------------------------------------------
def build_sandbox_document(artifact: PreviewArtifact, *, reload: int = 0) -> str:
    """The document for Streamlit's component frame: no script, a strict policy, and the page in a frame that may
    run scripts and nothing else. ``reload`` changes the document (not the page) so the frame starts over."""
    if artifact.kind != "web":
        raise ValueError("only web artifacts run in the sandbox")
    return (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{SANDBOX_POLICY}\">\n"
        "<meta name=\"referrer\" content=\"no-referrer\">\n"
        f"<!-- reload {int(reload)} -->\n"
        "<style>html,body{margin:0;height:100%;overflow:hidden;background:transparent}"
        "iframe{display:block;width:100%;height:100%;border:0;background:#fff}</style>\n"
        "</head>\n<body>"
        f"<iframe title=\"Live preview\" sandbox=\"{SANDBOX}\" referrerpolicy=\"no-referrer\" "
        f"srcdoc=\"{html.escape(artifact.source, quote=True)}\"></iframe>"
        "</body>\n</html>\n"
    )
