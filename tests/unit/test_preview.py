"""Live preview helpers (athena.ui.preview): which parts of the agents' replies are previewed, and the sandbox
document that runs them."""

from __future__ import annotations

from html.parser import HTMLParser

import pytest

from athena.ui import preview
from athena.ui.preview import MAX_PREVIEW_CHARS, PreviewArtifact


def fence(language: str, code: str) -> str:
    return f"```{language}\n{code}\n```"


class Tags(HTMLParser):
    """Every start tag of a document with its attributes, as the browser's tokenizer would see them."""

    def __init__(self, document: str) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.feed(document)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def named(self, name: str) -> list[dict[str, str | None]]:
        return [attrs for tag, attrs in self.tags if tag == name]


def web(source: str, language: str = "html", index: int = 0) -> PreviewArtifact:
    return PreviewArtifact(kind="web", language=language, source=source, title="HTML", message_index=index)


# Extraction -----------------------------------------------------------------------------------------------
def test_plain_text_has_nothing_to_preview():
    assert preview.extract_artifacts("The ticket is open.", 0) == ()
    assert preview.extract_artifacts("", 0) == ()


def test_an_html_block_is_a_web_artifact_with_its_code_unchanged():
    page = "<!doctype html>\n<h1>Hello</h1>"
    (artifact,) = preview.extract_artifacts(f"Here it is:\n{fence('html', page)}\nEnjoy.", 3)
    assert (artifact.kind, artifact.language, artifact.source, artifact.message_index) == ("web", "html", page, 3)
    assert artifact.title == "HTML"
    assert not artifact.too_large


@pytest.mark.parametrize("tag", ["HTML", "Html", "htm", "HTM"])
def test_language_tags_match_case_insensitively(tag):
    (artifact,) = preview.extract_artifacts(fence(tag, "<p>hi</p>"), 0)
    assert (artifact.kind, artifact.language) == ("web", "html")


def test_css_and_js_of_the_same_reply_are_merged_into_the_page():
    text = "\n".join([
        fence("html", "<html><head><title>t</title></head><body><button>Go</button></body></html>"),
        fence("css", "button { color: red; }"),
        fence("javascript", "document.querySelector('button').textContent = 'Ran';"),
    ])
    (artifact,) = preview.extract_artifacts(text, 0)
    source = artifact.source
    assert artifact.kind == "web"
    assert artifact.title == "HTML + CSS + JavaScript"
    assert source.index("<style>") < source.index("</head>")
    assert "button { color: red; }" in source
    assert source.index("<script>") > source.index("<button>")
    assert source.index("</script>") < source.index("</body>")
    assert "textContent = 'Ran'" in source


def test_merging_without_head_or_body_tags_still_puts_style_first_and_script_last():
    text = fence("html", "<p id=x>x</p>") + "\n" + fence("js", "x.textContent = 'y'") + "\n" + fence("css", "p{}")
    (artifact,) = preview.extract_artifacts(text, 0)
    assert artifact.source.startswith("<style>")
    assert artifact.source.endswith("</script>")
    assert artifact.title == "HTML + CSS + JavaScript"


def test_merged_code_cannot_close_its_own_tag_early():
    text = fence("html", "<p>x</p>") + "\n" + fence("js", "const s = '</script><b>';") + "\n" + fence(
        "css", "a::after { content: '</style>'; }")
    (artifact,) = preview.extract_artifacts(text, 0)
    assert artifact.source.count("</script>") == 1
    assert artifact.source.count("</style>") == 1
    assert "<\\/script>" in artifact.source and "<\\/style>" in artifact.source


def test_a_lone_svg_is_previewed_in_a_minimal_page():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><circle r="5"/></svg>'
    (artifact,) = preview.extract_artifacts(fence("svg", svg), 0)
    assert (artifact.kind, artifact.language, artifact.title) == ("web", "svg", "SVG")
    assert artifact.source.startswith("<!DOCTYPE html>")
    assert svg in artifact.source


@pytest.mark.parametrize(("tag", "code", "title"), [
    ("js", "document.body.textContent = 'hi';", "JavaScript"),
    ("javascript", "console.log(1)", "JavaScript"),
    ("css", "body { background: teal; }", "CSS"),
])
def test_lone_css_or_js_is_wrapped_in_a_minimal_page(tag, code, title):
    (artifact,) = preview.extract_artifacts(fence(tag, code), 0)
    assert (artifact.kind, artifact.title) == ("web", title)
    assert artifact.source.startswith("<!DOCTYPE html>")
    assert code in artifact.source
    wrapper = "<script>" if title == "JavaScript" else "<style>"
    assert wrapper in artifact.source


def test_css_and_js_without_html_share_one_page():
    (artifact,) = preview.extract_artifacts(fence("css", "p{}") + "\n" + fence("js", "1"), 0)
    assert artifact.title == "CSS + JavaScript"
    assert "<style>" in artifact.source and "<script>" in artifact.source


@pytest.mark.parametrize(("tag", "title"), [("python", "Python"), ("py", "Python"), ("bash", "Bash"),
                                            ("ts", "TypeScript"), ("rust", "Rust")])
def test_other_languages_are_code_artifacts_that_never_run(tag, title):
    (artifact,) = preview.extract_artifacts(fence(tag, "print('hi')"), 0)
    assert (artifact.kind, artifact.title, artifact.source) == ("code", title, "print('hi')")


def test_a_block_without_a_language_is_code_unless_it_is_clearly_a_page():
    (plain,) = preview.extract_artifacts(fence("", "ls -la"), 0)
    assert (plain.kind, plain.language, plain.title) == ("code", "", "Code")
    (page,) = preview.extract_artifacts(fence("", "<!DOCTYPE html>\n<p>hi</p>"), 0)
    assert (page.kind, page.language) == ("web", "html")
    (image,) = preview.extract_artifacts(fence("", "<svg viewBox='0 0 1 1'></svg>"), 0)
    assert (image.kind, image.language) == ("web", "svg")


def test_an_unclosed_fence_is_still_being_written_and_is_skipped():
    assert preview.extract_artifacts("Building it:\n```html\n<h1>Half", 0) == ()
    done = fence("html", "<p>done</p>") + "\n```js\nconsole.log("
    (artifact,) = preview.extract_artifacts(done, 0)
    assert "console.log(" not in artifact.source
    assert artifact.title == "HTML"


def test_empty_blocks_are_skipped():
    assert preview.extract_artifacts("```html\n\n```\n```python\n   \n```", 0) == ()


def test_several_pages_in_one_reply_each_get_an_artifact_in_order():
    text = fence("html", "<p>one</p>") + "\n" + fence("python", "x = 1") + "\n" + fence("svg", "<svg></svg>")
    artifacts = preview.extract_artifacts(text, 2)
    assert [(a.kind, a.language) for a in artifacts] == [("web", "html"), ("code", "python"), ("web", "svg")]
    assert {a.message_index for a in artifacts} == {2}


def test_a_page_over_the_size_cap_is_flagged_and_kept_for_download():
    big = "<p>" + "x" * MAX_PREVIEW_CHARS + "</p>"
    (artifact,) = preview.extract_artifacts(fence("html", big), 0)
    assert artifact.too_large
    assert artifact.source == big
    (small,) = preview.extract_artifacts(fence("html", "<p>x</p>"), 0)
    assert not small.too_large


def test_previewable_languages():
    assert {"html", "htm", "svg", "css", "js", "javascript"} == preview.PREVIEWABLE
    assert MAX_PREVIEW_CHARS == 200_000


# Which messages count ----------------------------------------------------------------------------------
def llm(text: str | None = None, *, tool_calls: list | None = None) -> dict:
    return {"event": "llm_call", "data": {"text": text, "tool_calls": tool_calls or []}}


def test_only_model_replies_are_read_never_the_users_text():
    events = [
        {"event": "run_created", "data": {}},
        llm(None, tool_calls=[{"name": "delegate"}]),
        llm("Report:\n" + fence("svg", "<svg></svg>")),
        {"event": "run_completed", "data": {"final_answer": "First answer\n" + fence("html", "<p>1</p>")}},
        {"event": "follow_up_added", "actor": "user:a", "data": {"message": fence("html", "<p>user</p>")}},
        llm("Second report"),
        {"event": "run_completed", "data": {"final_answer": fence("html", "<p>2</p>")}},
    ]
    from athena.ui import format as fmt

    detail = {"status": "completed", "task": fence("html", "<p>task</p>"), "final_answer": fence("html", "<p>2</p>"),
              "events": events}
    replies = preview.model_replies(detail, fmt.conversation(events))
    assert all("user" not in r and "task" not in r for r in replies)
    artifacts = preview.collect_artifacts(replies)
    assert [a.language for a in artifacts] == ["svg", "html", "html"]
    assert "<svg></svg>" in artifacts[0].source
    assert [a.source for a in artifacts[1:]] == ["<p>1</p>", "<p>2</p>"]
    # replies: the first report, the first answer, the second report (no code), the final answer
    assert [a.message_index for a in artifacts] == [0, 1, 3]


def test_a_failed_run_contributes_its_reports_but_not_its_error():
    events = [llm("Here:\n" + fence("html", "<p>r</p>"))]
    detail = {"status": "failed", "final_answer": None, "error": fence("html", "<p>err</p>"), "events": events}
    from athena.ui import format as fmt

    artifacts = preview.collect_artifacts(preview.model_replies(detail, fmt.conversation(events)))
    assert [a.source for a in artifacts] == ["<p>r</p>"]


def test_an_active_run_previews_what_has_arrived_so_far():
    events = [llm("Draft:\n" + fence("html", "<p>draft</p>"))]
    detail = {"status": "running", "final_answer": None, "events": events}
    from athena.ui import format as fmt

    (artifact,) = preview.collect_artifacts(preview.model_replies(detail, fmt.conversation(events)))
    assert artifact.source == "<p>draft</p>"


# The sandbox ---------------------------------------------------------------------------------------------
def test_the_page_runs_in_one_iframe_sandboxed_to_scripts_only():
    tags = Tags(preview.build_sandbox_document(web("<p>hi</p>")))
    (frame,) = tags.named("iframe")
    assert frame["sandbox"] == "allow-scripts"
    assert frame["referrerpolicy"] == "no-referrer"
    assert frame["srcdoc"] == "<p>hi</p>"


def test_the_outer_document_has_no_script_and_a_strict_policy():
    tags = Tags(preview.build_sandbox_document(web("<script>alert(1)</script>")))
    assert not tags.named("script")
    (policy,) = [m for m in tags.named("meta") if (m.get("http-equiv") or "").lower() == "content-security-policy"]
    directives = {d.split()[0]: d.split()[1:] for d in (policy["content"] or "").split(";") if d.strip()}
    assert directives["default-src"] == ["'none'"]
    assert directives["connect-src"] == ["'none'"]
    assert directives["form-action"] == ["'none'"]
    assert directives["base-uri"] == ["'none'"]
    assert directives["script-src"] == ["'unsafe-inline'"]
    assert "'self'" not in (policy["content"] or "") and "http" not in (policy["content"] or "")


@pytest.mark.parametrize("payload", [
    '"></iframe><script>alert(1)</script>',
    "'></iframe><img src=x onerror=alert(1)>",
    "</iframe><iframe src='https://example.com'></iframe>",
    "&quot; onload=&quot;alert(1)",
])
def test_the_page_cannot_escape_the_srcdoc_attribute(payload):
    document = preview.build_sandbox_document(web(payload))
    tags = Tags(document)
    assert [tag for tag, _ in tags.tags] == ["html", "head", "meta", "meta", "meta", "style", "body", "iframe"]
    (frame,) = tags.named("iframe")
    assert frame["srcdoc"] == payload
    assert set(frame) == {"title", "sandbox", "referrerpolicy", "srcdoc"}


@pytest.mark.parametrize("dangerous", ["allow-same-origin", "allow-top-navigation", "allow-popups", "allow-forms",
                                       "allow-modals", "allow-downloads"])
def test_no_permission_beyond_scripts_is_ever_granted(dangerous):
    assert dangerous not in preview.build_sandbox_document(web(f"<p>{dangerous}</p>")).replace(
        f"&lt;p&gt;{dangerous}&lt;/p&gt;", "")


def test_reload_changes_the_document_but_not_the_page():
    first = preview.build_sandbox_document(web("<p>x</p>"), reload=0)
    again = preview.build_sandbox_document(web("<p>x</p>"), reload=1)
    assert first != again
    assert Tags(first).named("iframe") == Tags(again).named("iframe")


def test_code_artifacts_have_no_sandbox_document():
    artifact = PreviewArtifact(kind="code", language="python", source="print(1)", title="Python", message_index=0)
    with pytest.raises(ValueError):
        preview.build_sandbox_document(artifact)
