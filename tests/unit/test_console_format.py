"""Console helpers: time formatting, filters, labels, Markdown escaping and the preferences schema."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from athena.preferences import UserPreferences
from athena.ui import format as fmt

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(seconds=3), "just now"),
        (timedelta(seconds=42), "42 s ago"),
        (timedelta(minutes=5, seconds=10), "5 min ago"),
        (timedelta(hours=3, minutes=59), "3 h ago"),
        (timedelta(days=1, hours=2), "yesterday"),
        (timedelta(days=4), "4 d ago"),
        (timedelta(days=30), "Nov 23"),
        (timedelta(seconds=-30), "just now"),  # clock skew never shows the future
    ],
)
def test_relative_times(delta, expected):
    assert fmt.relative(NOW - delta, NOW) == expected


def test_absolute_times_use_the_browser_time_zone():
    moment = datetime(2026, 12, 23, 9, 5, tzinfo=UTC)
    assert fmt.absolute(moment, "Asia/Kolkata", NOW) == "Dec 23, 14:35"
    assert fmt.absolute(moment, None, NOW) == "Dec 23, 09:05"
    assert fmt.absolute(moment, "Not/AZone", NOW) == "Dec 23, 09:05"
    assert fmt.absolute(moment - timedelta(days=400), "UTC", NOW) == "Nov 18 2025, 09:05"
    assert fmt.absolute(datetime(2026, 12, 3, 7, 0, tzinfo=UTC), "UTC", NOW) == "Dec 3, 07:00"


def test_when_handles_iso_strings_and_missing_values():
    assert fmt.when("2026-12-23T11:55:00+00:00", "relative", None, NOW) == "5 min ago"
    assert fmt.when(None, "relative", None, NOW) == "—"
    assert fmt.when("not a time", "absolute", None, NOW) == "—"
    assert fmt.age("2026-12-23T10:30:00+00:00", NOW) == "1 h"


def test_counts_and_filters():
    runs = [
        {"id": "a1", "status": "awaiting_approval", "task": "Checkout timeouts in EU"},
        {"id": "b2", "status": "running", "task": "Search index lag"},
        {"id": "c3", "status": "queued", "task": "Login errors"},
        {"id": "d4", "status": "completed", "task": "Checkout retry storm"},
        {"id": "e5", "status": "rejected", "task": "Refund everyone"},
        {"id": "f6", "status": "failed", "task": "Payments outage"},
    ]
    assert fmt.counts(runs) == {"review": 1, "active": 2, "completed": 1, "stopped": 2}
    assert [r["id"] for r in fmt.filter_runs(runs, "active", "")] == ["b2", "c3"]
    assert [r["id"] for r in fmt.filter_runs(runs, "all", "checkout")] == ["a1", "d4"]
    assert [r["id"] for r in fmt.filter_runs(runs, "stopped", "")] == ["e5", "f6"]
    assert [r["id"] for r in fmt.filter_runs(runs, "all", "c3")] == ["c3"]  # run id prefix
    assert fmt.filter_runs(runs, "unknown-view", "") == runs


def test_one_line_and_short_id():
    assert fmt.one_line("  two\n\nlines  ", 50) == "two lines"
    assert fmt.one_line("abcdefghij", 5) == "abcd…"
    assert fmt.short_id("180c1e05-2408-4076-acbe-69d28d8b6867") == "180c1e05"


def test_untrusted_names_never_reach_markdown_labels():
    assert fmt.field_label("ticket_title") == "Ticket title"
    for hostile in ("![x](http://evil/p.png)", ":red[alert]", "**bold**", "Title", "a b"):
        assert fmt.field_label(hostile) is None  # rendered with st.text instead
    assert fmt.tool_meta("![x](http://evil)").label == "Unknown tool"
    assert fmt.tool_meta("create_ticket").label == "Create ticket"


def test_event_labels_never_echo_unknown_tool_names():
    event = {"event": "llm_call", "actor": "llm:openai",
             "data": {"agent": "operator", "tool_calls": [{"name": "![x](http://evil)"}, {"name": "create_ticket"}]}}
    label = fmt.describe_event(event).label
    assert label == "Operator chose to unknown tool, create ticket"
    replay = {"event": "tool_result", "actor": "tool:create_ticket", "data": {"ok": True, "replayed": True}}
    assert fmt.describe_event(replay).label == "Create ticket done (result reused after restart)"
    decided = {"event": "approval_decided", "actor": "reviewer:mallory **bold**", "data": {"decision": "reject"}}
    assert fmt.describe_event(decided).label == "Rejected by a reviewer"


def test_every_status_has_a_label_icon_and_color():
    for status in ("queued", "running", "awaiting_approval", "completed", "rejected", "failed"):
        meta = fmt.status_meta(status)
        assert meta.label and meta.icon.startswith(":material/") and meta.color != ""


def test_active_run_marker_does_not_reuse_an_llm_mode_label():
    assert fmt.ACTIVE_MARKER == "Working"
    assert fmt.ACTIVE_MARKER not in {mode.label for mode in fmt.LLM_MODES.values()}


def test_preferences_defaults_and_validation():
    assert UserPreferences().model_dump() == {
        "refresh_seconds": 15, "default_view": "all", "page_size": 20, "time_format": "relative",
        "confirm_decisions": True, "default_provider": "server",
    }
    assert UserPreferences.model_validate({"page_size": 50}).page_size == 50
    for bad in ({"refresh_seconds": 7}, {"default_provider": "gemini"}, {"unknown": 1}):
        with pytest.raises(ValidationError):
            UserPreferences.model_validate(bad)

def test_safe_label_removes_markdown_from_sidebar_titles():
    hostile = "![x](http://evil/p.png) [click](http://evil) :red[alert] :material/key: **b** _i_ `c` $x$ <b>"
    label = fmt.safe_label(hostile, 200)
    for char in "![]():*_`$<>":
        assert char not in label
    assert fmt.safe_label("Checkout is failing for EU customers", 20) == "Checkout is failing…"
    assert fmt.safe_label("   ", 20) == "Untitled run"
    assert fmt.safe_label("# heading\n- item", 40) == "heading - item"


def test_history_label_colors_the_status_icon_and_keeps_the_task_safe():
    assert fmt.history_label("Checkout is failing", "completed", 40) == (
        ":green[:material/check_circle:] Checkout is failing")
    assert fmt.history_label("x", "awaiting_approval", 40).startswith(":orange[:material/pending_actions:] ")
    assert fmt.history_label("x", "mystery", 40) == ":gray[:material/help:] x"
    hostile = fmt.history_label(":red[boom] ![x](http://evil)", "failed", 80)
    prefix = ":red[:material/error:] "
    assert hostile.startswith(prefix)
    for char in "![]():":
        assert char not in hostile.removeprefix(prefix)


def test_history_groups_by_day_in_the_viewer_time_zone():
    assert fmt.history_group("2026-12-23T09:00:00+00:00", "UTC", NOW) == "Today"
    assert fmt.history_group("2026-12-22T09:00:00+00:00", "UTC", NOW) == "Yesterday"
    assert fmt.history_group("2026-12-18T09:00:00+00:00", "UTC", NOW) == "Previous 7 days"
    assert fmt.history_group("2026-12-01T09:00:00+00:00", "UTC", NOW) == "Previous 30 days"
    assert fmt.history_group("2026-10-01T09:00:00+00:00", "UTC", NOW) == "Older"
    # 23:30 UTC on the 22nd is already the 23rd in Kolkata
    assert fmt.history_group("2026-12-22T23:30:00+00:00", "Asia/Kolkata", NOW) == "Today"


def test_conversation_splits_turns_at_reviews_and_decisions():
    events = [{"event": e, "actor": a, "data": d} for e, a, d in [
        ("run_created", "user:maya", {}),
        ("run_started", "system:worker", {}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "delegate"}]}),
        ("approval_requested", "system:worker", {"id": "esc_1", "reason": "approve?"}),
        ("approval_decided", "reviewer:maya", {"decision": "approve", "comment": "ok"}),
        ("decision_applied", "system:worker", {}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "finish"}]}),
        ("run_completed", "system:worker", {}),
    ]]
    turns = fmt.conversation(events)
    assert [t["role"] for t in turns] == ["assistant", "user", "assistant"]
    assert turns[0]["escalation"]["id"] == "esc_1" and len(turns[0]["events"]) == 2
    assert turns[1]["data"]["decision"] == "approve"
    assert len(turns[2]["events"]) == 3
    assert fmt.steps_label(turns[2]["events"], working=False) == "Worked through 1 step"
    assert fmt.conversation([]) == [{"role": "assistant", "events": [], "escalation": None}]


def test_model_label_marks_shared_connections_only():
    own = {"provider_label": "Groq", "model": "llama-4", "source": "connection", "shared": False}
    shared = {**own, "shared": True}
    server = {"provider_label": "OpenAI", "model": "gpt", "source": "server", "shared": True, "default": True}
    assert fmt.model_label(own) == "Groq · llama-4"
    assert fmt.model_label(shared) == "Groq · llama-4 (shared)"
    assert fmt.model_label(server) == "OpenAI · gpt (default)"


def test_model_option_key_is_css_safe_stable_and_names_tier_and_company():
    option = {"ref": "connection:1b2c/openai/gpt-oss-20b:free", "tier": "free", "company": "openai"}
    key = fmt.model_option_key(option)
    assert key.startswith("model-opt-free-openai-") and key == fmt.model_option_key(dict(option))
    assert len(key.rsplit("-", 1)[1]) == 10 and all(c.isalnum() or c == "-" for c in key)
    assert fmt.model_option_key({**option, "ref": "anthropic"}) != key
    assert fmt.model_option_key("auto") == fmt.model_option_key({"ref": "auto"}) == "model-opt-auto"
    # Unknown or hostile values never reach the CSS class.
    odd = fmt.model_option_key({"ref": "x", "tier": "gold", "company": "evil\"]{}"})
    assert odd.startswith("model-opt-paid-generic-")


def test_model_row_label_is_safe_and_names_the_provider():
    own = {"provider_label": "Groq", "model": "llama-4:free", "source": "connection", "shared": False}
    assert fmt.model_row_label(own) == "llama-4∶free · Groq"
    assert fmt.model_row_label({**own, "shared": True}) == "llama-4∶free · Groq (shared)"
    assert "[" not in fmt.model_row_label({**own, "provider_label": "[x](http://evil)"})
    server = {"provider_label": "OpenAI", "model": "gpt-6.2-sol", "source": "server", "default": True}
    assert fmt.model_row_label(server) == "gpt-6.2-sol · OpenAI (default)"


def test_filter_models_matches_model_or_provider_and_caps_the_rows():
    models = [{"model": f"m-{i}", "provider_label": "OpenRouter"} for i in range(5)]
    models.append({"model": "llama-4", "provider_label": "Groq"})
    assert fmt.filter_models(models, "", limit=3) == (models[:3], 6)
    assert fmt.filter_models(models, "  GROQ ", limit=3) == ([models[5]], 1)
    assert fmt.filter_models(models, "m-4", limit=3) == ([models[4]], 1)
    assert fmt.filter_models(models, "nothing", limit=3) == ([], 0)


def test_tier_badge_free_green_paid_blue():
    assert fmt.tier_badge({"tier": "free"}) == ("Free", "green")
    assert fmt.tier_badge({"tier": "paid"}) == ("Paid", "blue")
    assert fmt.tier_badge({}) == ("Paid", "blue")


def test_effort_label():
    assert fmt.effort_label("xhigh") == "Extra high"
    assert fmt.effort_label("none") == "None"
    assert fmt.effort_label("max") == "Max"
    assert fmt.effort_label("medium") == "Medium"
    assert fmt.effort_label("weird") == "Weird"


def test_picker_order_puts_free_models_first_and_keeps_catalog_order():
    models = [{"ref": "a", "tier": "paid"}, {"ref": "b", "tier": "free"}, {"ref": "c", "tier": "paid"},
              {"ref": "d", "tier": "free"}]
    assert [m["ref"] for m in fmt.picker_order(models)] == ["b", "d", "a", "c"]


def test_effort_choice_keeps_an_offered_value_else_the_default():
    option = {"reasoning_efforts": ["low", "medium", "high"], "default_effort": "medium"}
    assert fmt.effort_choice(option, "high") == "high"
    assert fmt.effort_choice(option, "xhigh") == "medium"
    assert fmt.effort_choice(option, None) == "medium"
    assert fmt.effort_choice({"reasoning_efforts": [], "default_effort": None}, "high") is None
    assert fmt.effort_choice(None, "high") is None


def test_conversation_keeps_answers_and_replies_in_order():
    events = [{"event": e, "actor": a, "data": d} for e, a, d in [
        ("run_started", "system:worker", {}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "finish"}]}),
        ("run_completed", "system:worker", {"final_answer": "Hi! What should I look into?"}),
        ("run_completed", "system:worker", {"final_answer": "Hi! What should I look into?"}),  # a re-sync
        ("follow_up_added", "user:guest:abc", {"reply_id": 7, "message": "EU checkout timeouts"}),
        ("follow_up_started", "system:worker", {"reply_id": 7}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "finish"}]}),
        ("run_completed", "system:worker", {"final_answer": "RB-PAY-007 covers it."}),
    ]]
    turns = fmt.conversation(events)
    assert [(t["role"], t.get("kind")) for t in turns] == [("assistant", None), ("user", "reply"), ("assistant", None)]
    assert turns[0]["answer"] == "Hi! What should I look into?"
    assert turns[1]["data"]["message"] == "EU checkout timeouts" and turns[1]["actor"] == "user:guest:abc"
    assert turns[2]["answer"] == "RB-PAY-007 covers it."
    assert fmt.steps_label(turns[2]["events"], working=False) == "Worked through 1 step"


# Fenced code in model output ------------------------------------------------------------------------------
def _parts(text):
    return [(s.kind, s.content, s.language) for s in fmt.split_code_blocks(text)]


def test_plain_text_is_one_unchanged_segment():
    text = "  Restart the payments pod.\n\nThen watch the error rate.  "
    assert _parts(text) == [("text", text, "")]


def test_empty_text_has_no_segments():
    assert fmt.split_code_blocks("") == []
    assert fmt.split_code_blocks("\n  \n") == []


def test_one_fenced_block_between_prose():
    text = "Grid setup:\n\n```js\nconst GRID = 20;\nconst CELL = canvas.width / GRID;\n```\n\nThat is all."
    assert _parts(text) == [
        ("text", "Grid setup:", ""),
        ("code", "const GRID = 20;\nconst CELL = canvas.width / GRID;", "js"),
        ("text", "That is all.", ""),
    ]


def test_multiple_blocks_and_tilde_fences():
    text = "```py\nprint(1)\n```\nand\n~~~sql\nSELECT 1;\n~~~"
    assert _parts(text) == [("code", "print(1)", "py"), ("text", "and", ""), ("code", "SELECT 1;", "sql")]


def test_block_without_language():
    assert _parts("```\nplain\n```") == [("code", "plain", "")]


def test_unterminated_fence_keeps_the_rest_as_code():
    assert _parts("Run:\n```bash\nkubectl get pods\n\nkubectl logs x") == [
        ("text", "Run:", ""),
        ("code", "kubectl get pods\n\nkubectl logs x", "bash"),
    ]


def test_code_content_is_preserved_exactly():
    code = "    indented\n\n\tTabbed  \n"
    assert _parts(f"```\n{code}```") == [("code", code.removesuffix("\n"), "")]


def test_prose_blank_lines_are_trimmed_and_empty_prose_dropped():
    text = "\n\n  Intro line\n\n```js\nx\n```\n\n\n```js\ny\n```\n"
    assert _parts(text) == [("text", "  Intro line", ""), ("code", "x", "js"), ("code", "y", "js")]


def test_info_string_uses_only_its_first_word():
    assert _parts("```python title=x\nx = 1\n```")[0][2] == "python"


def test_a_shorter_or_different_fence_does_not_close_a_block():
    text = "````md\n```js\nx\n```\n````"
    assert _parts(text) == [("code", "```js\nx\n```", "md")]
    assert _parts("```\na\n~~~\nb\n```") == [("code", "a\n~~~\nb", "")]


def test_crlf_and_cr_line_endings_close_the_fence():
    expected = [("text", "Run:", ""), ("code", "x = 1", "js"), ("text", "Done", "")]
    assert _parts("Run:\r\n```js\r\nx = 1\r\n```\r\nDone") == expected
    assert _parts("Run:\r```js\rx = 1\r```\rDone") == expected


def test_list_indented_fence_strips_its_indent_from_the_code():
    text = "1. Install:\n   ```bash\n   npm install\n     --save x\n   ```\n2. Run it."
    assert _parts(text) == [
        ("text", "1. Install:", ""),
        ("code", "npm install\n  --save x", "bash"),
        ("text", "2. Run it.", ""),
    ]


def test_deeply_nested_list_fence_is_recognized():
    text = "- Step:\n    - Nested:\n        ```py\n        print(1)\n\n        print(2)\n        ```\n- Next"
    assert _parts(text) == [
        ("text", "- Step:\n    - Nested:", ""),
        ("code", "print(1)\n\nprint(2)", "py"),
        ("text", "- Next", ""),
    ]


def test_body_lines_indented_less_than_the_fence_keep_their_text():
    assert _parts("    ```\n  a\nb\n    ```") == [("code", "a\nb", "")]


def test_segments_are_immutable():
    segment = fmt.split_code_blocks("```js\nx\n```")[0]
    with pytest.raises(AttributeError):
        segment.content = "y"


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("js", ("JS", "JavaScript", "javascript")),
        ("JavaScript", ("JS", "JavaScript", "javascript")),
        ("ts", ("TS", "TypeScript", "typescript")),
        ("typescript", ("TS", "TypeScript", "typescript")),
        ("py", ("PY", "Python", "python")),
        ("python", ("PY", "Python", "python")),
        ("json", ("JSON", "JSON", "json")),
        ("bash", ("SH", "Bash", "bash")),
        ("sh", ("SH", "Shell", "bash")),
        ("zsh", ("SH", "Shell", "bash")),
        ("powershell", ("PS", "PowerShell", "powershell")),
        ("ps1", ("PS", "PowerShell", "powershell")),
        ("sql", ("SQL", "SQL", "sql")),
        ("yml", ("YML", "YAML", "yaml")),
        ("html", ("HTML", "HTML", "html")),
        ("css", ("CSS", "CSS", "css")),
        ("go", ("GO", "Go", "go")),
        ("rs", ("RS", "Rust", "rust")),
        ("java", ("JAVA", "Java", "java")),
        ("c", ("C", "C", "c")),
        ("c++", ("C++", "C++", "cpp")),
        ("diff", ("DIFF", "Diff", "diff")),
        ("text", ("", "Plain text", None)),
        ("plaintext", ("", "Plain text", None)),
        ("", ("", "Code", None)),
    ],
)
def test_code_language_known_tags(tag, expected):
    assert fmt.code_language(tag) == expected


def test_code_language_unknown_but_clean_tag_is_shown_as_is():
    assert fmt.code_language("kotlin") == ("", "kotlin", "kotlin")


@pytest.mark.parametrize("tag", ["<script>", "a b", "**bold**", ":red[x]", "x" * 21, "[link](http://x)"])
def test_code_language_rejects_unsafe_tags(tag):
    assert fmt.code_language(tag) == ("", "Plain text", None)


# Skills and custom agents --------------------------------------------------------------------------------
AGENT = {"id": "a1", "name": "Pager Pal", "skill_ids": ["s1", "s2"]}


def test_agent_picker_label_names_the_agent_and_counts_skills():
    assert fmt.agent_picker_label(None, 0) == "ATHENA"
    assert fmt.agent_picker_label(None, 1) == "ATHENA · 1 skill"
    assert fmt.agent_picker_label(AGENT, 3) == "Pager Pal · 3 skills"


def test_agent_picker_label_cleans_untrusted_names():
    label = fmt.agent_picker_label({"name": "**x** :red[y] [z](http://e)"}, 0)
    for unsafe in ("*", "[", "]", "(", ":"):
        assert unsafe not in label


def test_option_keys_are_stable_and_plain():
    assert fmt.agent_option_key(None) == "composer-agent-default"
    assert fmt.agent_option_key("3f2a-11") == "composer-agent-3f2a-11"
    assert fmt.skill_option_key("3f2a-11") == "composer-skill-3f2a-11"
    assert fmt.skill_option_key("a b<c>") == "composer-skill-abc"  # only key-safe characters reach CSS classes


def test_skill_source_badge():
    assert fmt.skill_source_badge({"source": "github"}) == ("GitHub", "blue", ":material/code:")
    assert fmt.skill_source_badge({"source": "upload"}) == ("Uploaded", "gray", ":material/upload_file:")
    assert fmt.skill_source_badge({}) == ("Uploaded", "gray", ":material/upload_file:")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/o/r/tree/main/s", "https://github.com/o/r/tree/main/s"),
        ("https://raw.githubusercontent.com/o/r/main/SKILL.md", "https://raw.githubusercontent.com/o/r/main/SKILL.md"),
        ("o/r/skills/x", None),  # shorthand: no link
        ("javascript:alert(1)", None),
        ("https://github.com.evil.example/x", None),
        ("http://github.com/o/r", None),
        (None, None),
    ],
)
def test_skill_source_link_only_for_github(url, expected):
    assert fmt.skill_source_link({"source": "github", "source_url": url}) == expected


def test_skill_source_link_ignores_uploads():
    assert fmt.skill_source_link({"source": "upload", "source_url": "https://github.com/o/r"}) is None


def test_skill_saved_message_tells_an_update_from_a_new_skill():
    assert fmt.skill_saved_message({"name": "triage", "created": True}, "Installed") == "Installed triage."
    assert fmt.skill_saved_message({"name": "triage"}, "Saved") == "Saved triage."  # an older API: assume new
    assert fmt.skill_saved_message({"name": "triage", "created": False}, "Installed") == (
        "Updated triage: it replaced your skill with the same name.")
    assert fmt.skill_saved_message({"name": "**x**", "created": True}, "Saved") == "Saved x."  # safe label


def test_run_skill_ids_sends_only_the_extra_skills_in_order():
    assert fmt.run_skill_ids(None, ["s3", "s1", "s3"]) == ["s3", "s1"]
    assert fmt.run_skill_ids(AGENT, ["s3", "s1", "s4"]) == ["s3", "s4"]
    assert fmt.run_skill_ids(AGENT, []) == []
    assert fmt.run_skill_ids({"id": "a2"}, ["s1"]) == ["s1"]
