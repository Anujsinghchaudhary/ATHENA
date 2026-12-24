"""Skill parsing, uploads and GitHub installs (athena.skills). No stack, no network."""

from __future__ import annotations

import io
import zipfile

import httpx2
import pytest

from athena import skills
from athena.skills import InvalidSkill, SkillFetchError

VALID = """---
name: incident-triage
description: Triage incidents by severity before acting.
license: MIT
allowed-tools: Bash
---
# Incident triage

Check the severity policy first.
"""


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


# --- parse_skill_md -------------------------------------------------------------------------------------------


def test_parse_valid_skill():
    parsed = skills.parse_skill_md(VALID)
    assert parsed.name == "incident-triage"
    assert parsed.description == "Triage incidents by severity before acting."
    assert parsed.instructions == "# Incident triage\n\nCheck the severity policy first."


def test_parse_strips_quotes_and_normalizes_the_name():
    parsed = skills.parse_skill_md("---\nname: \"Incident Triage_V2\"\ndescription: 'Quoted text'\n---\nBody")
    assert parsed.name == "incident-triage-v2"
    assert parsed.description == "Quoted text"


def test_parse_ignores_extra_keys():
    parsed = skills.parse_skill_md(VALID)
    assert "MIT" not in parsed.description
    assert "Bash" not in parsed.instructions


def test_parse_accepts_windows_newlines_and_a_bom():
    parsed = skills.parse_skill_md("\ufeff" + VALID.replace("\n", "\r\n"))
    assert parsed.name == "incident-triage"
    assert "\r" not in parsed.instructions


def test_parse_strips_control_characters():
    parsed = skills.parse_skill_md("---\nname: x\ndescription: a\x00b\x07c\n---\nline\x1b[31m one\n\tindented")
    assert parsed.description == "abc"
    assert parsed.instructions == "line[31m one\n\tindented"


@pytest.mark.parametrize(
    "text",
    [
        "name: x\ndescription: y\nBody",  # no frontmatter
        "---\nname: x\ndescription: y\nBody",  # frontmatter never closed
        "---\nname: bad/name\ndescription: y\n---\nBody",
        "---\nname: -leading\ndescription: y\n---\nBody",
        "---\nname: " + "a" * 65 + "\ndescription: y\n---\nBody",
        "---\ndescription: y\n---\nBody",  # missing name
        "---\nname: x\n---\nBody",  # missing description
        "---\nname: x\ndescription: " + "d" * 1025 + "\n---\nBody",
        "---\nname: x\ndescription: y\n---\n   \n",  # empty body
    ],
)
def test_parse_rejects_invalid_files(text):
    with pytest.raises(InvalidSkill):
        skills.parse_skill_md(text)


def test_parse_rejects_oversize_files():
    text = "---\nname: x\ndescription: y\n---\n" + "a" * skills.MAX_SKILL_BYTES
    with pytest.raises(InvalidSkill, match=f"{skills.MAX_SKILL_BYTES // 1000} KB"):
        skills.parse_skill_md(text)


def test_invalid_skill_is_a_value_error():
    assert issubclass(InvalidSkill, ValueError)


# --- skill_text_from_upload -----------------------------------------------------------------------------------


def test_upload_markdown():
    assert skills.skill_text_from_upload("SKILL.md", VALID.encode()) == VALID


def test_upload_markdown_with_bom():
    assert skills.skill_text_from_upload("skill.MD", b"\xef\xbb\xbf" + VALID.encode()) == VALID


def test_upload_rejects_bad_utf8():
    with pytest.raises(InvalidSkill):
        skills.skill_text_from_upload("SKILL.md", b"\xff\xfe\x00bad")


def test_upload_rejects_oversize_markdown():
    with pytest.raises(InvalidSkill):
        skills.skill_text_from_upload("SKILL.md", b"a" * (skills.MAX_SKILL_BYTES + 10))


def test_upload_zip_picks_the_shortest_skill_md_path():
    data = _zip({
        "pack/nested/deeper/SKILL.md": b"---\nname: deep\ndescription: d\n---\nDeep",
        "pack/skill.md": VALID.encode(),
        "pack/README.md": b"not this",
    })
    assert skills.skill_text_from_upload("pack.zip", data) == VALID


def test_upload_zip_without_skill_md():
    with pytest.raises(InvalidSkill, match="SKILL.md"):
        skills.skill_text_from_upload("pack.zip", _zip({"README.md": b"hello"}))


def test_upload_zip_refuses_a_large_member_by_its_declared_size():
    data = _zip({"SKILL.md": b"a" * (skills.MAX_SKILL_BYTES + 1)})
    with pytest.raises(InvalidSkill):
        skills.skill_text_from_upload("pack.zip", data)


def test_upload_rejects_a_broken_zip():
    with pytest.raises(InvalidSkill):
        skills.skill_text_from_upload("pack.zip", b"not a zip")


@pytest.mark.parametrize("filename", ["skill.txt", "skill.py", "SKILL", "skill.tar.gz"])
def test_upload_rejects_other_extensions(filename):
    with pytest.raises(InvalidSkill):
        skills.skill_text_from_upload(filename, VALID.encode())


# --- github_raw_url -------------------------------------------------------------------------------------------

RAW = "https://raw.githubusercontent.com"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme/skills", f"{RAW}/acme/skills/HEAD/SKILL.md"),
        ("https://github.com/acme/skills/", f"{RAW}/acme/skills/HEAD/SKILL.md"),
        ("https://github.com/acme/skills.git", f"{RAW}/acme/skills/HEAD/SKILL.md"),
        ("https://github.com/acme/skills/tree/main/triage", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        ("https://github.com/acme/skills/tree/v1.2/a/b", f"{RAW}/acme/skills/v1.2/a/b/SKILL.md"),
        ("https://github.com/acme/skills/tree/main", f"{RAW}/acme/skills/main/SKILL.md"),
        ("https://github.com/acme/skills/blob/main/triage/SKILL.md", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        ("https://github.com/acme/skills/blob/main/docs/other.md", f"{RAW}/acme/skills/main/docs/other.md"),
        ("https://github.com/acme/skills/blob/main/triage", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        (f"{RAW}/acme/skills/main/triage/SKILL.md", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        (f"{RAW}/acme/skills/main/triage", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        ("acme/skills", f"{RAW}/acme/skills/HEAD/SKILL.md"),
        ("acme/skills/triage", f"{RAW}/acme/skills/HEAD/triage/SKILL.md"),
        ("  https://github.com/acme/skills#readme  ", f"{RAW}/acme/skills/HEAD/SKILL.md"),
        # Addresses pasted without https:// (the form the console's help text shows).
        ("github.com/acme/skills", f"{RAW}/acme/skills/HEAD/SKILL.md"),
        ("github.com/acme/skills/tree/main/triage", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        ("GitHub.com/acme/skills/blob/main/triage/SKILL.md", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        ("www.github.com/acme/skills/tree/main/triage", f"{RAW}/acme/skills/main/triage/SKILL.md"),
        ("raw.githubusercontent.com/acme/skills/main/triage", f"{RAW}/acme/skills/main/triage/SKILL.md"),
    ],
)
def test_github_raw_url_accepts(url, expected):
    assert skills.github_raw_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/acme/skills",
        "https://example.com/acme/skills",
        "https://gist.github.com/acme/skills",
        "https://github.com.evil.example/acme/skills",
        "https://user@github.com/acme/skills",
        "https://user:pw@github.com/acme/skills",
        "https://github.com:8443/acme/skills",
        "https://github.com/acme/skills/tree/main/../../other",
        "https://github.com/acme/../skills",
        "acme/../skills",
        "https://github.com/acme/skills?ref=main",
        "https://github.com/acme",
        "https://github.com/acme/skills/issues/1",
        "https://github.com/acme/skills/blob/main",
        f"{RAW}/acme/skills",
        "https://github.com/acme/sk%2e%2eills",
        "acme",
        "file:///etc/passwd",
        "ftp://github.com/acme/skills",
        "",
        # A host other than GitHub's, typed without a scheme: GitHub owners never contain a dot.
        "example.com/acme/skills",
        "gist.github.com/acme/skills",
        "github.com/acme",
        "github.com/acme/skills?ref=main",
    ],
)
def test_github_raw_url_rejects(url):
    with pytest.raises(InvalidSkill):
        skills.github_raw_url(url)


def test_a_scheme_less_other_host_is_refused_with_a_clear_message():
    with pytest.raises(InvalidSkill, match="Only github.com and raw.githubusercontent.com"):
        skills.github_raw_url("example.com/acme/skills")


# --- fetch_github_skill ---------------------------------------------------------------------------------------


def _transport(seen: list[httpx2.Request], response: httpx2.Response) -> httpx2.MockTransport:
    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return response

    return httpx2.MockTransport(handler)


def test_fetch_returns_the_text_from_raw_githubusercontent():
    seen: list[httpx2.Request] = []
    text = skills.fetch_github_skill("https://github.com/acme/skills/tree/main/triage", timeout_s=5,
                                     transport=_transport(seen, httpx2.Response(200, text=VALID)))
    assert text == VALID
    assert [r.url.host for r in seen] == ["raw.githubusercontent.com"]
    assert str(seen[0].url) == f"{RAW}/acme/skills/main/triage/SKILL.md"


def test_fetch_maps_404_to_invalid_skill():
    with pytest.raises(InvalidSkill, match="No SKILL.md"):
        skills.fetch_github_skill("acme/skills", timeout_s=5,
                                  transport=_transport([], httpx2.Response(404, text="secret body")))


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(500, text="secret body"),
        httpx2.Response(403, text="secret body"),
        httpx2.Response(301, headers={"Location": "https://evil.example/x"}, text="secret body"),
    ],
)
def test_fetch_maps_errors_and_redirects_to_fetch_error(response):
    seen: list[httpx2.Request] = []
    with pytest.raises(SkillFetchError) as info:
        skills.fetch_github_skill("acme/skills", timeout_s=5, transport=_transport(seen, response))
    assert "secret" not in str(info.value)
    assert len(seen) == 1  # the redirect is never followed


def test_fetch_refuses_a_body_past_the_size_cap():
    big = httpx2.Response(200, content=b"a" * (skills.MAX_SKILL_BYTES + 1))
    with pytest.raises((InvalidSkill, SkillFetchError)):
        skills.fetch_github_skill("acme/skills", timeout_s=5, transport=_transport([], big))


def test_fetch_maps_network_errors_and_timeouts():
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("boom", request=request)

    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    for handler in (refuse, slow):
        with pytest.raises(SkillFetchError):
            skills.fetch_github_skill("acme/skills", timeout_s=5, transport=httpx2.MockTransport(handler))


def test_fetch_refuses_other_hosts_before_any_request():
    seen: list[httpx2.Request] = []
    with pytest.raises(InvalidSkill):
        skills.fetch_github_skill("https://example.com/x", timeout_s=5,
                                  transport=_transport(seen, httpx2.Response(200, text=VALID)))
    assert seen == []
